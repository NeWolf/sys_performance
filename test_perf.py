import base64
import hashlib
import io
import json
import re
import tempfile
import unittest
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote

from perf_parser import iter_records, parse_line, rotation_key
from perf_store import Store, capture_naming, safe_filename

SAMPLE = """S,946684800123,7,42.04,25.09,14.17,0.00,3.25,9326,14725,5399
P,946684800123,5589,14.54,116.30,14.54,0.52,CFS,2,S,45,247120,4292,0,0,156,469,184,246,585,com.desaysv.engmode
D,946684800123,2349.90,2939
DE,946684800123,qcom_hgsl,1201.10,2394
DE,946684800123,qcom system,1082.20,412
DP,946684800123,1361,413664,78,/system/bin/surfaceflinger
"""


class ReportMarkup(HTMLParser):
    def __init__(self, report):
        super().__init__()
        self.tags = []
        self.scripts = []
        self.styles = []
        self.processes = []
        self.capture = None
        self.tables = []
        self.feed(report)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == "div":
            self.tables.append(attrs.get("data-table"))
        if tag == "tr" and "data-process" in attrs and "all" in self.tables:
            self.processes.append(attrs)
        if tag == "script":
            self.scripts.append([attrs, ""])
            self.capture = "script"
        elif tag == "style":
            self.capture = "style"

    def handle_endtag(self, tag):
        if tag == "div" and self.tables:
            self.tables.pop()
        if tag == self.capture:
            self.capture = None

    def handle_data(self, data):
        if self.capture == "script":
            self.scripts[-1][1] += data
        elif self.capture == "style":
            self.styles.append(data)


    def payload(self):
        header = json.loads(self.scripts[0][1])
        if header.get('report_compressed') == 1:
            blocks = self.scripts[1:-2]
            assert json.loads(self.scripts[-2][1]) == len(blocks)
            compressed = base64.b64decode(''.join(raw for _, raw in blocks))
            import zlib
            data = json.loads(zlib.decompress(compressed, -zlib.MAX_WBITS))
        elif header.get('report_chunks') != 1:
            # Decode encoded system/process data so tests see original list formats.
            from perf_report_ui import decode_system_data, decode_full_cycles
            decode_full_cycles(header)
            decode_system_data(header)
            return header
        else:
            holder = {}
            blocks = self.scripts[1:-2]
            assert json.loads(self.scripts[-2][1]) == len(blocks)
            for attrs, raw in blocks:
                operation = json.loads(raw)
                path, value = operation[:2]
                parent, key = holder, 'data'
                for part in path:
                    parent, key = parent[key], part
                if len(operation) == 2:
                    if isinstance(parent, list) and key == len(parent):
                        parent.append(value)
                    else:
                        parent[key] = value
                elif value == 'text':
                    parent[key] += operation[2]
                else:
                    assert len(parent[key]) == value
                    parent[key].extend(operation[2])
            data = holder['data']
        # Decode encoded system/process data so tests see original list formats.
        from perf_report_ui import decode_system_data, decode_full_cycles
        decode_full_cycles(data)
        decode_system_data(data)
        return data


class ReportAssertions:
    def assert_report(self, report):
        from perf_report_ui import JS, REPORT_CSP

        markup = ReportMarkup(report)
        self.assertGreaterEqual(len(markup.scripts), 2)
        json_attrs, raw = markup.scripts[0]
        js_attrs, script = markup.scripts[-1]
        self.assertEqual(json_attrs, {"type": "application/json", "id": "report-data"})
        from perf_report_ui import REPORT_DATA_CHUNK_CHARS
        for attrs, content in markup.scripts[:-1]:
            self.assertEqual(attrs['type'], 'application/json')
            self.assertLessEqual(len(content), REPORT_DATA_CHUNK_CHARS)
            self.assertNotRegex(content, r"[<>&]")
        self.assertEqual(js_attrs, {})
        self.assertEqual(script, JS)
        digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
        directives = dict(part.strip().split(" ", 1) for part in REPORT_CSP.split(";"))
        self.assertEqual(directives["script-src"], "'sha256-" + digest + "'")
        self.assertEqual(directives["default-src"], "'none'")
        self.assertNotRegex(raw, r"[<>&]")
        data = markup.payload()
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["process_fields"],
                         ["cpu", "cpu1c", "rss_kb", "rd_kb", "wr_kb", "rchar_kb", "wchar_kb"])
        self.assertEqual(data["full_cycle_schema"], ["cycle", "ts", *data["process_fields"],
                         "pids", "p_records"])
        self.assertEqual(data["cycle_axis_schema"], ["cycle", "ts"])
        self.assertEqual(len(markup.processes), len(data["processes"]))
        self.assertEqual({p["data-process"] for p in markup.processes},
                         {p["id"] for p in data["processes"]})
        forbidden = {"link", "iframe", "img", "object", "embed", "base", "form",
                     "audio", "video", "source", "foreignobject", "use", "image", "animate", "set"}
        self.assertFalse(forbidden.intersection(tag for tag, _ in markup.tags))
        for tag, attrs in markup.tags:
            self.assertFalse(any(key.startswith("on") for key in attrs), (tag, attrs))
            self.assertFalse({"src", "srcset", "xlink:href", "srcdoc", "action"}.intersection(attrs))
            if "href" in attrs:
                self.assertTrue(attrs["href"].startswith("#"), attrs)
            if "style" in attrs:
                self.assertNotRegex(attrs["style"].lower(), r"url\s*\(|@import|expression\s*\(")
            if tag == "meta":
                self.assertNotEqual(attrs.get("http-equiv", "").lower(), "refresh")
        policies = [attrs["content"] for tag, attrs in markup.tags
                    if tag == "meta" and attrs.get("http-equiv", "").lower() == "content-security-policy"]
        self.assertEqual(policies, [REPORT_CSP])
        self.assertNotRegex("".join(markup.styles).lower(), r"url\s*\(|@import|expression\s*\(")
        return data

    def assert_metric(self, metric, count, values):
        self.assertEqual(metric["count"], count)
        self.assertEqual([metric[key] for key in ("min", "avg", "p95", "p99", "max")], values)

    def run_report_script(self, script):
        """Send UTF-8 JavaScript via stdin to avoid Windows command-line limits."""
        import shutil
        import subprocess

        node = shutil.which("node")
        self.assertIsNotNone(node, "报告 JavaScript 回归需要 Node.js，不允许跳过")
        result = subprocess.run([node, "--input-type=commonjs", "-"], input=script,
                                text=True, encoding="utf-8", capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def report_lines(self, points, field, divisor=1, mark_runs=False):
        """Execute the shipped ECharts series builder; transport script via stdin."""
        source = (Path(__file__).parent / "report_assets/report.js").read_text(encoding="utf-8")
        prefix = source[:source.index("  const observer =")]
        script = "const input = " + json.dumps(dict(
            points=points, field=field, divisor=divisor, mark_runs=mark_runs)) + ";\n" + """
global.document = {
  getElementById: () => ({textContent: JSON.stringify({
    process_fields: [], full_cycle_schema: [], cycle_axis_schema: []
  })}),
  documentElement: {classList: {add() {}}}
};
""" + prefix + """
const points = input.mark_runs ? markRuns(input.points, [input.field]) : input.points;
console.log(JSON.stringify(lineSeries(points, input.field, input.field, '#123456', input.divisor)));
})();
"""
        groups = json.loads(self.run_report_script(script))
        for group in groups:
            self.assertEqual(group["type"], "line")
            self.assertFalse(group["connectNulls"])
            self.assertTrue(group["data"])
            self.assertTrue(all(a[0] < b[0] for a, b in zip(group["data"], group["data"][1:])))
        return [group["data"] for group in groups]

    def assert_lines(self, groups, points, edges):
        self.assertEqual(sum(len(group) for group in groups), points)
        self.assertEqual(sum(len(group) - 1 for group in groups), edges)

    def assert_report_independent(self, sid, baseline):
        from unittest.mock import patch
        from perf_report import render_report

        with patch.object(self.store, "group_analysis", side_effect=AssertionError("报告不应读取分组")), \
                patch.object(self.store, "report_settings", side_effect=AssertionError("报告不应读取手工设置")):
            report = render_report(self.store, sid)
        self.assertEqual(report, baseline)
        return self.assert_report(report)


class ReportChunkTests(ReportAssertions, unittest.TestCase):
    def test_chunk_roundtrip_nested_arrays_and_safe_text(self):
        from unittest.mock import patch
        from perf_report_ui import report_data_scripts
        source = (Path(__file__).parent / 'report_assets/report.js').read_text(encoding='utf-8')
        prefix = source[:source.index('  const data = await readReportData();')]
        payload = {
            'systems': [{'cycle_axis': [[i, i * 1000] for i in range(250)]}],
            'processes': [{'name': '进程</script>&', 'full_cycles': [
                [i, None, [i, i + 1], 0.125] for i in range(500)]}],
            'long_text': '中文</script>&' * 150,
            '__proto__': {'polluted': True},
            'constructor': {'prototype': {'polluted': True}},
            'empty': [], 'nested': [[['x' * 900]]],
        }
        with patch('perf_report_ui.REPORT_DATA_CHUNK_CHARS', 512):
            markup = ReportMarkup(''.join(report_data_scripts(payload)) + '<script></script>')
        self.assertEqual(markup.payload(), payload)
        self.assertGreater(len(markup.scripts), 10)
        nodes = {}
        for attrs, raw in markup.scripts[:-1]:
            self.assertLessEqual(len(raw), 512)
            self.assertNotRegex(raw, r'[<>&]')
            nodes[attrs['id']] = raw
        script = 'const rawNodes = ' + json.dumps(nodes) + ';\n' + """
const nodes = new Map(Object.entries(rawNodes).map(([id, textContent]) =>
  [id, {textContent, remove() { nodes.delete(id); }}]));
global.document = {getElementById: id => nodes.get(id)};
""" + prefix + """
const result = await readReportData();
if (nodes.size || Object.prototype.polluted) throw new Error('数据文本未释放或原型被修改');
console.log(JSON.stringify(result));
})();
"""
        self.assertEqual(json.loads(self.run_report_script(script)), payload)

    def test_chunk_reader_rejects_missing_and_reordered_blocks(self):
        source = (Path(__file__).parent / 'report_assets/report.js').read_text(encoding='utf-8')
        prefix = source[:source.index('  const data = await readReportData();')]
        self.run_report_script("""
const nodes = new Map([
  ['report-data', {report_chunks:1}], ['report-chunk-count', 2],
  ['report-chunk-1', [[], []]], ['report-chunk-2', [[], 5, [1]]]
]);
global.document = {getElementById: id => nodes.has(id) ? {textContent:JSON.stringify(nodes.get(id))} : null};
""" + prefix + """
let errors = 0;
try { await readReportData(); } catch (e) { if (e.message.includes('顺序无效')) errors++; }
nodes.delete('report-chunk-2');
try { await readReportData(); } catch (e) { if (e.message.includes('缺失')) errors++; }
if (errors !== 2) throw new Error('未拒绝损坏数据块');
})();
""")


class ParserTests(unittest.TestCase):
    def test_protocol(self):
        records = list(iter_records(io.BytesIO(SAMPLE.encode())))
        self.assertEqual(len(records), 6)
        self.assertTrue(all(r.error is None for r in records))
        self.assertEqual(records[0].data["mem_used_mb"], 5399)
        self.assertEqual(records[1].data["wr_kb"], 156)
        self.assertEqual(records[4].data["exporter"], "qcom system")

    def test_bad_unknown_and_partial(self):
        rows = list(iter_records(io.BytesIO(b"X,123\nS,12\nD,1,nan,2\nD,1,2,3")))
        self.assertIsNone(rows[0].kind)
        self.assertTrue(all(row.error for row in rows[1:]))

    def test_name_and_signed_delta(self):
        text = SAMPLE.splitlines()[1].replace("4292", "-4292") + " extra arg"
        _, data = parse_line(text)
        self.assertEqual(data["rss_delta_kb"], -4292)
        self.assertTrue(data["name"].endswith("extra arg"))
        self.assertEqual(parse_line("DP,1,2,18446744073709551615,1,test")[1]["size_kb"], 2 ** 64 - 1)

    def test_rotation(self):
        self.assertEqual(sorted(["perf.log", "perf.1.log", "perf.4.log"], key=rotation_key),
                         ["perf.4.log", "perf.1.log", "perf.log"])


class CpuReferenceTests(unittest.TestCase):
    def test_memory_boundaries_and_unknown(self):
        from perf_metrics import system_cpu_reference

        for memory, capacity in ((14725, 800), (20617, 700), (16383, 800),
                                 (16384, None), (18431, None), (18432, 700),
                                 (22528, 700), (22529, None), (None, None),
                                 (0, None), (-1, None), (True, None),
                                 ("14725", None), (float("nan"), None),
                                 (float("inf"), None), (10 ** 400, None)):
            with self.subTest(memory=memory):
                data = dict(mem_total_mb=memory, cpu_total=50)
                result = system_cpu_reference(data)
                self.assertEqual(result["cpu_capacity"], capacity)
                self.assertEqual(result["cpu_platform"], {800: "8255", 700: "8295"}.get(capacity))
                self.assertEqual(result["cpu_single_core"], capacity / 2 if capacity else None)
                self.assertEqual(result["cpu_detection"], "memory" if capacity else "unknown")
                self.assertEqual(data["cpu_total"], 50)

    def test_explicit_priority_top_raw_and_missing(self):
        from perf_metrics import system_cpu_reference

        for capacity in (700, 800, 1600):
            data = dict(cpu_capacity=capacity, mem_total_mb=14725, cpu_total=50)
            result = system_cpu_reference(data)
            self.assertEqual(result["cpu_capacity"], capacity)
            self.assertEqual(result["cpu_detection"], "explicit")
            self.assertEqual(result["cpu_single_core"], capacity / 2)
            data.update(source_format="top", cpu_single_core=123)
            self.assertEqual(system_cpu_reference(data)["cpu_single_core"], 123)
            for raw in (None, True, "123", float("nan"), float("inf")):
                data["cpu_single_core"] = raw
                self.assertIsNone(system_cpu_reference(data)["cpu_single_core"])
        for capacity in (None, 0, -1, True, "700", float("inf")):
            result = system_cpu_reference(dict(cpu_capacity=capacity, mem_total_mb=20617, cpu_total=0))
            self.assertEqual(result["cpu_capacity"], 700)
            self.assertEqual(result["cpu_single_core"], 0)
        self.assertIsNone(system_cpu_reference(dict(mem_total_mb=14725))["cpu_single_core"])
        self.assertEqual(system_cpu_reference(dict(source_format="top", cpu_single_core=123))
                         ["cpu_single_core"], 123)


class MetricPrecisionTests(ReportAssertions, unittest.TestCase):
    # Explicit expectations shared across runtimes, never computed by production helpers.
    ROUND_CASES = [(1.005, 1.01), (-1.005, -1.01), (2.675, 2.68),
                   (-2.675, -2.68), (0.0049, 0), (-0.0049, 0),
                   (0.005, 0.01), (-0.005, -0.01), (1e-7, 0), (1200, 1200)]
    SCALE_CASES = [(1.005, 1, 1, 1.01), (100, 1.005, 1, 101),
                   (100, 1, 1.005, 99.01), (1.005, 1.005, 1.005, 1.01),
                   (1, 1, 8, 0.13), (-1, 1, 8, -0.13),
                   (1, 1, -8, -0.13), (1, 0.004, 1, 0),
                   (1, 1, 0.004, None), (1, 1, -0.004, None),
                   (1, 1, 0, None), (None, 1, 1, None)]
    PID_CASES = [({'pids': [3, 1, 3, 2]}, '3, 1, 2'),
                 ({'pids': [1, 2, 3, 4], 'pid_changes': 7}, 'PID变化7次'),
                 ({'pids': [1, 2, 3, 4], 'pid_changes': 0}, 'PID变化0次'),
                 ({'pids': [1, 2, 3, 4]}, 'PID变化未知次'),
                 ({'pids': [1, 2, 3, 4], 'pid_changes': True}, 'PID变化未知次')]

    def shared_script(self, checks):
        source = Path('report_assets/report.js').read_text(encoding='utf-8')
        source = source[:source.index('  const observer =')] + source[
            source.index('  function exactStats('):source.index('  // Never derive MB statistics')]
        harness = """
const assert = require('node:assert/strict');
const document = {documentElement:{classList:{add(){}}},
  getElementById:()=>({textContent:JSON.stringify({process_fields:[],full_cycle_schema:[],cycle_axis_schema:[]})})};
"""
        return harness + source + '\n' + checks + '\n})();'

    def test_python_rounding_scale_sum_difference_and_format(self):
        import math
        from perf_metrics import round_metric, scale_metric, sum_metrics, subtract_metric
        from perf_report_ui import number
        for value, expected in self.ROUND_CASES:
            with self.subTest(round=value):
                self.assertEqual(round_metric(value), expected)
        self.assertEqual(math.copysign(1, round_metric(-0.0049)), 1)
        for a, b, c, expected in self.SCALE_CASES:
            with self.subTest(scale=(a, b, c)):
                self.assertEqual(scale_metric(a, b, c), expected)
        for value in (None, True, '1.005', float('nan'), float('inf'), -float('inf')):
            with self.subTest(invalid=value):
                self.assertIsNone(round_metric(value))
                for args in ((value, 1, 1), (1, value, 1), (1, 1, value)):
                    self.assertIsNone(scale_metric(*args))
        self.assertEqual(sum_metrics([1.005, 1.005, -0.005]), 2.01)
        self.assertIsNone(sum_metrics([]))
        self.assertIsNone(sum_metrics([1, None]))
        self.assertEqual(subtract_metric(1.005, 0.004), 1.01)
        self.assertIsNone(subtract_metric(1, True))
        self.assertEqual([number(v) for v in (1200, -0.004, 1.005, None)],
                         ['1,200.00', '0', '1.01', '—'])

    def test_javascript_rounding_scale_sum_and_statistics(self):
        checks = 'const rounds = ' + json.dumps(self.ROUND_CASES) + ';\n'
        checks += 'const scales = ' + json.dumps(self.SCALE_CASES) + ';\n'
        checks += """
for (const [value,expected] of rounds) assert.equal(roundMetric(value),expected);
assert.equal(Object.is(roundMetric(-0.0049),-0),false);
for (const value of [null,true,'1.005',NaN,Infinity,-Infinity]) {
  assert.equal(roundMetric(value),null);
  for (const args of [[value,1,1],[1,value,1],[1,1,value]]) assert.equal(scaleMetric(...args),null);
}
assert.equal(sum([1.005,1.005,-0.005,null]),2.01);
assert.equal(sum([null]),null);
assert.equal(sum([]),null);
assert.deepEqual([1200,-0.004,1.005,null].map(fmt),['1,200.00','0','1.01','—']);
assert.equal(fmtCount(1200),'1,200');
assert.deepEqual(exactStats([0,1.005,1.005,null,true].map(v=>({v})),'v'),
  {count:3,min:0,avg:0.67,p95:1.01,p99:1.01,max:1.01,total:2.02});
for (const [a,b,c,expected] of scales) assert.equal(scaleMetric(a,b,c),expected,JSON.stringify([a,b,c]));
"""
        self.run_report_script(self.shared_script(checks))

    def test_io_auto_units_across_python_javascript_and_frontend(self):
        from perf_report_ui import io_number, grid
        cases = [(None, '—'), (0, '0'), (-0.004, '0'),
                 (1.005, '1.01 KB'), (-1.005, '-1.01 KB'),
                 (1023.99, '1,023.99 KB'), (1024, '1.00 MB'),
                 (-1536, '-1.50 MB'), (1024 ** 2, '1.00 GB'),
                 (1024 ** 3, '1.00 TB'), (1024 ** 4, '1.00 PB'),
                 (1200 * 1024 ** 4, '1,200.00 PB')]
        for value, expected in cases:
            self.assertEqual(io_number(value), expected)
            self.assertEqual(io_number(value, True), expected)
        for value in (float('nan'), float('inf'), -float('inf')):
            self.assertEqual(io_number(value, True), '—')
        html = grid(['物理读峰值 KB/周期', '累计读 KB'], [[1536, 1024 ** 2], [None, 0]])
        self.assertIn('<th scope="col">物理读峰值</th>', html)
        self.assertNotIn('自动单位', html)
        stats_html = grid(['指标', '单位', '有效样本', '峰值'], [['物理读', 'KB/周期', 1, 1536]])
        self.assertNotIn('自动单位', stats_html)
        self.assertIn('data-sort="KB/周期"></td>', stats_html)
        self.assertIn('>1.50 MB</td>', stats_html)
        self.assertIn('data-io-unit="cycle" data-sort="1536.0">1.50 MB</td>', html)
        self.assertIn('data-io-unit="total" data-sort="1048576.0">1.00 GB', html)
        self.assertIn('data-sort="">—', html)
        checks = 'const cases = ' + json.dumps(cases) + ';\n' + r'''
for (const [value, expected] of cases) {
  assert.equal(fmtIO(value), expected);
  assert.equal(fmtIO(value, true), expected);
}
for (const value of [NaN, Infinity, -Infinity]) assert.equal(fmtIO(value, true), '—');
const fs = require('node:fs'), ts = require('./frontend/node_modules/typescript');
const source = fs.readFileSync('frontend/src/api.ts', 'utf8');
const compiled = ts.transpileModule(source, {compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS}}).outputText;
const api = {};
new Function('exports','require',compiled)(api, name => {
  assert.equal(name,'react'); return {};
});
for (const [value, expected] of cases) {
  for (const unit of ['KB/周期', 'KB / 周期']) {
    assert.equal(api.formatStatistic(value,unit,true),expected);
    assert.equal(api.formatStatistic(value,unit),expected);
  }
}
for (const value of [undefined, NaN, Infinity, -Infinity]) assert.equal(api.formatStatistic(value,'KB/周期'),'—');
assert.equal(api.formatStatistic(1.005,'%'),'1.01 %');
assert.equal(api.formatStatistic(-1.005,'百分点'),'-1.01 百分点');
'''
        self.run_report_script(self.shared_script(checks))

    def test_python_pid_labels(self):
        from perf_metrics import pid_label
        self.assertIsNone(pid_label({'pids': []}))
        for process, expected in self.PID_CASES:
            with self.subTest(process=process):
                self.assertEqual(pid_label(process), expected)

    def test_javascript_pid_labels(self):
        checks = 'const cases = ' + json.dumps(self.PID_CASES) + ';\n'
        checks += """
assert.equal(pidLabel({pids:[]}),'—');
for (const [process,expected] of cases) {
  assert.equal(pidLabel(process),expected);
  assert.equal(processLabel({...process,name:'worker'}),
    'worker · '+(new Set(process.pids).size > 3 ? '' : 'PID ')+expected);
}
"""
        self.run_report_script(self.shared_script(checks))


class CaptureNamingTests(unittest.TestCase):
    def test_methods_milliseconds_and_capture_time_priority(self):
        started = 1700000000123
        stamp = datetime.fromtimestamp(started / 1000).strftime("%Y%m%d%H%M")
        for method in ("本地导入", "SysMonitor", "Top"):
            with self.subTest(method=method):
                self.assertEqual(capture_naming(method, "车机 A", started, 946684800123), {
                    "name": f"{method}_{stamp}", "capture_method": method,
                    "device_name": "车机 A", "capture_started_at": started,
                    "naming_time_source": "capture",
                })
        with self.assertRaises(ValueError):
            capture_naming("unsupported")

    def test_local_timezone_not_utc_and_minute_precision(self):
        import os
        import time
        from unittest.mock import patch
        if not hasattr(time, "tzset"):
            self.skipTest("平台不支持切换本地时区")
        try:
            for zone, stamp in (("UTC0", "200001010000"), ("CST-8", "200001010800")):
                with self.subTest(zone=zone), patch.dict(os.environ, TZ=zone):
                    time.tzset()
                    self.assertEqual(capture_naming(first_ts=946684800123)["name"],
                                     f"本地导入_{stamp}")
        finally:
            time.tzset()

    def test_missing_invalid_time_falls_back_without_using_current_time(self):
        for invalid in (None, "bad", float("nan"), float("inf"), -float("inf"), 10**100):
            with self.subTest(invalid=invalid):
                fallback = capture_naming(started_at=invalid, first_ts=0)
                self.assertEqual(fallback["capture_started_at"], 0)
                self.assertEqual(fallback["naming_time_source"], "first_record")
                unknown = capture_naming(device_name=" . ", started_at=invalid, first_ts=invalid)
                self.assertEqual(unknown["name"], "本地导入_未知时间")
                self.assertIsNone(unknown["capture_started_at"])
                self.assertEqual(unknown["naming_time_source"], "unknown")
        self.assertEqual(capture_naming(started_at=0, first_ts=1000)["naming_time_source"], "capture")

    def test_safe_filename_paths_controls_and_reserved_names(self):
        unsafe = '../车机\\路径/:*?"<>|\r\n\x00\x1f\x7f\x85\u202e\u2066. '
        safe = safe_filename(unsafe)
        self.assertIn("车机", safe)
        self.assertNotRegex(safe, r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
        self.assertEqual(safe, safe.strip(". "))
        self.assertEqual(safe_filename(" . "), "未知设备")
        self.assertEqual(safe_filename("", fallback="report"), "report")
        for name in ("CON", "nul.txt", "COM1", "Lpt9.log"):
            with self.subTest(name=name):
                self.assertEqual(safe_filename(name), "_" + name)
        self.assertEqual(safe_filename("normal.name"), "normal.name")

    def test_utf8_byte_limits_do_not_split_characters(self):
        for limit in (1, 2, 3, 4, 179, 180, 220):
            with self.subTest(limit=limit):
                safe = safe_filename("A" + "车😀" * 100, max_bytes=limit)
                self.assertLessEqual(len(safe.encode("utf-8")), limit)
                self.assertNotIn("\ufffd", safe)
        for value in ("CON." + "x" * 300, "NUL." + "车" * 120):
            with self.subTest(reserved=value[:4]):
                self.assertLessEqual(len(safe_filename(value).encode("utf-8")), 220)
        naming = capture_naming(device_name="车" * 120, first_ts=0)
        self.assertEqual(naming["device_name"], "车" * 60)
        self.assertLessEqual(len((naming["name"] + ".html").encode("utf-8")), 255)


class StoreTests(ReportAssertions, unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "test.sqlite3")

    def test_sqlite_metric_precision_and_empty_aggregates(self):
        with self.store.connect() as db:
            for value, expected in MetricPrecisionTests.ROUND_CASES + [
                    (None, None), ('1.005', None), (float('inf'), None)]:
                with self.subTest(scalar=value):
                    self.assertEqual(db.execute('SELECT metric_round(?)', (value,)).fetchone()[0], expected)
            db.execute('CREATE TEMP TABLE observations(value)')
            for values, expected in (([1.005, 1.005, -0.005, None, 'invalid'], (2.01, 0.67)),
                                     ([-1.005, -1.005, 0.005], (-2.01, -0.67)),
                                     ([1.00, 1.01], (2.01, 1.01)),
                                     ([-1.00, -1.01], (-2.01, -1.01)),
                                     ([None, '1.005'], (None, None)), ([], (None, None))):
                with self.subTest(values=values):
                    db.execute('DELETE FROM observations')
                    db.executemany('INSERT INTO observations VALUES (?)', [(v,) for v in values])
                    self.assertEqual(tuple(db.execute(
                        'SELECT metric_sum(value),metric_avg(value) FROM observations').fetchone()), expected)

    def test_capture_name_migration_preserves_data_and_is_idempotent(self):
        from perf_report import render_report
        sid = self.import_sample()["id"]
        marker = "capture_names_without_device_v1"
        cases = [
            ("SysMonitor", "车机_A", "202609221234"),
            ("Top", "device-1", "未知时间"),
            ("本地导入", "未知设备", "200001010000"),
        ]
        expected = {}
        with self.store.connect() as db:
            original = dict(db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
            for index, (method, device, stamp) in enumerate(cases):
                identity = sid if index == 0 else f"legacy-{index}"
                summary = json.loads(original["summary"])
                summary.update(capture_method=method, device_name=device)
                old_name = f"{method}_{device}_{stamp}"
                if index == 0:
                    db.execute("UPDATE sessions SET name=?,summary=? WHERE id=?",
                               (old_name, json.dumps(summary), identity))
                else:
                    db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                               (identity, old_name, original["created"], identity, json.dumps(summary)))
                expected[identity] = f"{method}_{stamp}"
            for identity, name, summary in (
                    ("custom", "自定义报告", {"capture_method": "Top", "device_name": "车机"}),
                    ("missing", "Top_车机_202609221234", {}),
                    ("mismatch", "Top_其他车机_202609221234", {"capture_method": "Top", "device_name": "车机"})):
                db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                           (identity, name, original["created"], identity, json.dumps(summary)))
                expected[identity] = name
            for identity in expected:
                for table in ("report_cache", "report_compact_cache"):
                    db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (identity, "old", b"old report"))
                db.execute("INSERT INTO analysis_cache VALUES (?,?,?)", (identity, "S", "{}"))
            before = {row["id"]: dict(row) for row in db.execute("SELECT * FROM sessions")}
            records = [tuple(row) for row in db.execute("SELECT * FROM records ORDER BY id")]
            analysis = [tuple(row) for row in db.execute("SELECT * FROM analysis_cache ORDER BY session")]
            db.execute("DELETE FROM store_migrations WHERE name=?", (marker,))
        reopened = Store(self.store.path)
        with reopened.connect() as db:
            for row in db.execute("SELECT * FROM sessions"):
                self.assertEqual(dict(row), dict(before[row["id"]], name=expected[row["id"]]))
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM records ORDER BY id")], records)
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM analysis_cache ORDER BY session")], analysis)
            for table in ("report_cache", "report_compact_cache"):
                self.assertEqual({row[0] for row in db.execute(f"SELECT session FROM {table}")},
                                 {"custom", "missing", "mismatch"})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM store_migrations WHERE name=?",
                                        (marker,)).fetchone()[0], 1)
        self.assertEqual(reopened.import_files([("perf.log", io.BytesIO(SAMPLE.encode()))]),
                         {"id": sid, "duplicate": True})
        for style in ("default", "compact"):
            render_report(reopened, sid, style=style)
        with reopened.connect() as db:
            caches = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY session")]
                      for table in ("report_cache", "report_compact_cache")}
        again = Store(self.store.path)
        with again.connect() as db:
            for table, rows in caches.items():
                self.assertEqual([tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY session")], rows)
        self.assertEqual(again.session(sid)["name"], expected[sid])

    def test_precision_migration_invalidates_all_caches_once(self):
        from perf_metrics import PRECISION_VERSION
        from perf_report import render_report
        tables = ('analysis_cache', 'report_cache', 'report_compact_cache',
                  'process_rank_v3', 'process_rank_ready_v3', 'process_name_rank_v2',
                  'process_name_ready_v2', 'process_rss_rank_v1', 'process_rss_ready_v1')
        sid = self.import_sample()['id']

        def populate(store):
            store.processes(sid)
            store.processes(sid, merge_names=True)
            store.statistics(sid, 'P')
            render_report(store, sid)
            render_report(store, sid, style='compact')

        def snapshot(db, table):
            return [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]

        populate(self.store)
        marker = 'metric_precision_' + PRECISION_VERSION
        with self.store.connect() as db:
            raw = snapshot(db, 'records')
            self.assertTrue(raw)
            for table in tables:
                self.assertTrue(snapshot(db, table), table)
            self.assertEqual(db.execute('DELETE FROM store_migrations WHERE name=?', (marker,)).rowcount, 1)
        reopened = Store(self.store.path)
        with reopened.connect() as db:
            self.assertEqual(snapshot(db, 'records'), raw)
            for table in tables:
                self.assertEqual(snapshot(db, table), [], table)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM store_migrations WHERE name=?',
                                         (marker,)).fetchone()[0], 1)
        populate(reopened)
        with reopened.connect() as db:
            rebuilt = {table: snapshot(db, table) for table in tables}
            self.assertTrue(all(rebuilt.values()))
        again = Store(self.store.path)
        with again.connect() as db:
            self.assertEqual(snapshot(db, 'records'), raw)
            for table in tables:
                self.assertEqual(snapshot(db, table), rebuilt[table], table)

    def test_pid_observed_sets_gap_and_segment_reset(self):
        from perf_report_data import build_report_data
        p, s = GroupStoreTests.p, GroupStoreTests.s
        text = (s(1) + p(1, 11, 'worker') + p(1, 22, 'worker') + p(1, 11, 'worker') +
                s(2) + p(2, 22, 'worker') + p(2, 11, 'worker') + s(3) +
                s(4) + p(4, 22, 'worker') + p(4, 11, 'worker') +
                s(5) + p(5, 33, 'worker') + s(6) + p(6, 44, 'worker') +
                s(7) + p(7, 11, 'worker') + p(7, 22, 'worker') +
                s(0) + p(0, 55, 'worker') + s(1) + p(1, 55, 'worker'))
        sid = self.import_sample(text)['id']
        rows = sorted(self.store.processes(sid, merge_names=True), key=lambda row: row['segment'])
        self.assertEqual([r['pid_changes'] for r in rows], [3, 0])
        self.assertEqual([r['pids'] for r in rows], [[11, 22, 33, 44], [55]])
        self.assertEqual(rows[0]['pid_path'], [[11, 22], [33], [44], [11, 22]])
        self.assertEqual(rows[1]['pid_path'], [[55]])
        self.assertEqual(sorted(Store(self.store.path).processes(sid, merge_names=True),
                                key=lambda row: row['segment']), rows)
        processes = sorted(build_report_data(self.store, sid)['processes'], key=lambda row: row['segment'])
        self.assertEqual([r['pid_changes'] for r in processes], [3, 0])
        self.assertEqual([r['pids'] for r in processes], [[11, 22, 33, 44], [55]])
        self.assertEqual([[e['ts'] for e in p['pid_path']] for p in processes], [[1, 5, 6, 7], [0]])
        self.assertEqual([[e['pids'] for e in p['pid_path']] for p in processes],
                         [[[11, 22], [33], [44], [11, 22]], [[55]]])
        for process in processes:
            by_time = {row[1]: row[0] for row in process['full_cycles']}
            self.assertEqual([e['cycle'] for e in process['pid_path']],
                             [by_time[e['ts']] for e in process['pid_path']])
        from perf_report import render_report
        from perf_report_ui import pid_monitor
        for style in ('default', 'compact'):
            with self.subTest(style=style):
                html = render_report(self.store, sid, style=style)
                markup = ReportMarkup(html)
                monitors = [attrs for tag, attrs in markup.tags
                            if tag == 'details' and attrs.get('class') == 'panel pid-monitor']
                # Merged-session rendering: one PID monitor for the whole session.
                self.assertEqual(len(monitors), 1)
                self.assertTrue('open' not in monitors[0])
                self.assertEqual(html.count('<summary>PID 变化监测</summary>'), 1)
                # Merged mode renders merged processes (same-name across segments combined).
                # Segment 0 cycles 1-7 offset to 0-6; segment 1 cycles 8-9 stay 8-9.
                merged_worker = dict(processes[0])
                merged_worker['pids'] = [11, 22, 33, 44, 55]
                merged_worker['pid_path'] = [
                    dict(cycle=0, ts=1, pids=[11, 22]),
                    dict(cycle=4, ts=5, pids=[33]),
                    dict(cycle=5, ts=6, pids=[44]),
                    dict(cycle=6, ts=7, pids=[11, 22]),
                    dict(cycle=8, ts=0, pids=[55])]
                merged_worker['pid_changes'] = 4
                self.assertIn(pid_monitor([merged_worker], merged=True,
                                          module_by_name={'worker': ''}), html)
                self.assertEqual(html.count('>首次观察</td>'), 1)
                self.assertEqual(html.count('>PID 集合变化</td>'), 4)
                self.assertEqual(render_report(self.store, sid, style=style), html)
                script_hash = base64.b64encode(hashlib.sha256(markup.scripts[-1][1].encode()).digest()).decode()
                self.assertIn("sha256-" + script_hash, html)

    def test_pid_monitor_search_isolated_and_complete(self):
        source = Path('report_assets/report.js').read_text(encoding='utf-8')
        setup = source[source.index('  function setupPidMonitor('):source.index('  function setupSegment(')]
        self.assertIn("runChunked(monitors, setupPidMonitor, 1)", source)
        self.run_report_script(setup + r'''
const assert = require('node:assert/strict');
function monitor(specs) {
  const input = {value:'', addEventListener(type, fn) { this[type] = fn; }};
  const count = {}, empty = {};
  const groups = specs.map(([search, rows]) => ({dataset:{pidSearch:search}, hidden:false,
    querySelectorAll(selector) { assert.equal(selector,'tr'); return Array(rows).fill({}); }}));
  const root = {
    querySelector(selector) {
      return {'.pid-search':input, '.pid-count':count, '.pid-empty':empty}[selector];
    },
    querySelectorAll(selector) { assert.equal(selector,'tbody[data-pid-search]'); return groups; }
  };
  setupPidMonitor(root);
  return {input, count, empty, groups,
    search(value) { input.value=value; input.input(); },
    visible() { return groups.map(g => !g.hidden); }};
}
const a = monitor([['Worker 11, 22, 33, 44', 4], ['[system] 55', 1], ['DP-only 66', 1],
                   ['"<script>& 77', 1]]);
const b = monitor([['Worker 99', 1]]);
assert.deepEqual(a.visible(), [true,true,true,true]);
assert.match(a.count.textContent, /4 \/ 4.*3 次/);
a.search(' wOrKeR ');
assert.deepEqual(a.visible(), [true,false,false,false]);
assert.match(a.count.textContent, /1 \/ 4.*3 次/);
a.search('22');
assert.deepEqual(a.visible(), [true,false,false,false]);
assert.equal(a.groups[0].querySelectorAll('tr').length, 4);
assert.deepEqual(b.visible(), [true]);
a.search('[system]');
assert.deepEqual(a.visible(), [false,true,false,false]);
a.search('66');
assert.deepEqual(a.visible(), [false,false,true,false]);
a.search('"<script>&');
assert.deepEqual(a.visible(), [false,false,false,true]);
a.search('.*');
assert.deepEqual(a.visible(), [false,false,false,false]);
assert.equal(a.empty.hidden, false);
assert.match(a.empty.textContent, /没有匹配/);
a.search('');
assert.deepEqual(a.visible(), [true,true,true,true]);
assert.equal(a.empty.hidden, true);
const empty = monitor([]);
assert.equal(empty.empty.hidden, false);
assert.equal(empty.empty.textContent, '本采集段未观察到 PID 集合变化。');
assert.match(empty.count.textContent, /0 \/ 0.*0 次/);
''')

    def test_pid_monitor_safe_static_and_empty(self):
        from datetime import datetime
        from perf_report_ui import pid_monitor
        name = '\"><script>alert(1)</script>&worker'
        processes = [dict(name=name, pids=[11, None], pid_path=[
            dict(cycle=0, ts=946684800000, pids=[11, None]),
            dict(cycle=7, ts=946684807456, pids=[22])]),
            dict(name='no-path', pids=[], pid_path=[]),
            dict(name='unchanged', pids=[33], pid_path=[
                dict(cycle=0, ts=946684800000, pids=[33])])]
        html = pid_monitor(processes)
        markup = ReportMarkup(html)
        self.assertFalse(markup.scripts)
        self.assertNotIn('data-process=', html)
        self.assertNotIn('data-table=', html)
        for ts in (946684800000, 946684807456):
            expected = datetime.fromtimestamp(ts / 1000).strftime('%Y-%m-%d %H:%M:%S')
            self.assertIn('<td>' + expected + '</td>', html)
        self.assertNotRegex(html, r'\d{2}:\d{2}:\d{2}(?:\.\d+|[+-]\d{2}:\d{2})')
        self.assertIn('<td>11, 未知</td><td>22</td>', html)
        self.assertNotIn('no-path', html)
        self.assertNotIn('unchanged', html)
        self.assertIn('本采集段未观察到 PID 集合变化。', pid_monitor(processes[1:]))
        self.assertIn('本采集段未观察到 PID 集合变化。', pid_monitor([]))
        self.assertNotIn(' hidden', pid_monitor([]))
        for content in (html, pid_monitor(processes[1:]), pid_monitor([])):
            self.assertTrue(content.startswith(
                '<details class="panel pid-monitor"><summary>PID 变化监测</summary>'))
            self.assertTrue(content.endswith('</table></div></details>'))
        search = [a['data-pid-search'] for t, a in markup.tags if t == 'tbody']
        self.assertEqual(search, [name + ' 11, 未知'])

    def import_sample(self, text=SAMPLE):
        return self.store.import_files([("perf.log", io.BytesIO(text.encode()))])

    def test_platform_reference_report_and_comparison_basis(self):
        from perf_compare import compare_sessions
        from perf_report import render_report

        sessions = []
        for memory, platform, factor in ((14725, "8255", 8), (20617, "8295", 7)):
            with self.subTest(platform=platform):
                sid = self.import_sample(SAMPLE.replace("14725", str(memory)))["id"]
                sessions.append(sid)
                reference = self.store.process_references(sid, 0)
                self.assertAlmostEqual(reference["points"][0]["cpu_single_core"], 42.04 * factor)
                self.assertEqual(reference["points"][0]["cpu_total"], 42.04)
                html = render_report(self.store, sid)
                payload = self.assert_report(html)
                system = payload["systems"][0]
                self.assertEqual(system["cpu_reference_note"], reference["cpu_reference_note"])
                self.assertIn(platform + " 满载 " + str(factor * 100) + "%", html)
                self.assertEqual(system["series"]["points"][0]["cpu_platform"], platform)
                self.assertAlmostEqual(system["series"]["points"][0]["cpu_single_core"], 42.04 * factor)
                self.assertAlmostEqual(system["metrics"]["cpu_total"]["avg"], 42.04 * factor)
                self.assertNotIn("cpu_single_core", system["metrics"])
                process = next(p for p in payload["processes"] if p["name"] == "com.desaysv.engmode")
                self.assertEqual(process["metrics"]["cpu1c"]["avg"], 116.30)
        comparison = compare_sessions(self.store, *sessions)
        self.assertEqual(comparison["system"]["cpu_total"]["statistics"]["avg"],
                         dict(baseline=42.04, target=42.04, delta=0, percent=0))

    def test_mixed_platform_reference_sampling_and_unknown(self):
        from perf_report_data import build_report_data

        lines = []
        for i in range(900):
            memory = 14725 if i == 397 else 16384 if i == 398 else 20617
            lines.append(f"S,{946684800000 + i * 1000},7,50,20,10,0,0,9326,{memory},5399\n")
        sid = self.import_sample("".join(lines))["id"]
        reference = self.store.process_references(sid, 0, limit=1)
        self.assertEqual(reference["points"][0]["cpu_single_core"], 400)
        raw = build_report_data(self.store, sid)
        report = raw["systems"][0]
        self.assertEqual(report["cpu_reference_note"], reference["cpu_reference_note"])
        for phrase in ("8255 满载 800%", "8295 满载 700%", "不推定满载值"):
            self.assertIn(phrase, reference["cpu_reference_note"])
        self.assertTrue(report["series"]["sampled"])
        self.assertEqual(max(p["cpu_single_core"] or 0 for p in report["series"]["points"]), 400)
        points = self.store.process_references(sid, 0)["points"]
        self.assertEqual([p["cpu_single_core"] for p in points[397:400]], [400, None, 350])
        runs = {p["_run_cpu_single_core"] for p in report["series"]["points"]
                if p["cpu_single_core"] is not None}
        self.assertEqual(len(runs), 2)
        from perf_report_ui import prepare_display
        self.assertEqual(report["metrics"]["cpu_total"]["avg"], 50)
        self.assertEqual(report["cpu_exceedances"]["valid_samples"], 900)
        display = prepare_display(raw)["systems"][0]
        for field, base in (("cpu_total", 50), ("cpu_user", 20), ("cpu_sys", 10),
                            ("cpu_iow", 0), ("cpu_irq", 0), ("cpu_idle", 50)):
            metric = display["metrics"][field]
            self.assertEqual(metric["count"], 899)
            self.assertEqual(metric["avg"], {50: 350.06, 20: 140.02, 10: 70.01, 0: 0}[base])
            self.assertEqual([metric[key] for key in ("min", "p95", "p99", "max")],
                             [base * 7, base * 7, base * 7, base * 8])
            sampled = display["series"]["points"]
            self.assertEqual(max(p[field] or 0 for p in sampled), base * 8)
            valid_runs = {p["_run_" + field] for p in sampled if p[field] is not None}
            self.assertEqual(len(valid_runs), 2)
            for point in sampled:
                if point["cpu_capacity"] is None:
                    self.assertIsNone(point[field])
        unknown_id = self.import_sample(SAMPLE.replace("14725", "16384"))["id"]
        unknown = prepare_display(build_report_data(self.store, unknown_id))["systems"][0]
        self.assert_metric(unknown["metrics"]["cpu_total"], 0, [None] * 5)
        self.assertIsNone(unknown["series"]["points"][0]["cpu_total"])

    def test_comparison_exact_samples_and_missing(self):
        from perf_compare import compare_sessions
        a = self.import_sample()["id"]
        b = self.import_sample(SAMPLE.replace("42.04", "50.04"))["id"]
        with self.store.connect() as db:
            db.execute("DELETE FROM records WHERE session IN (?,?)", (a, b))
            rows = []
            def add(sid, part, cycle, pid, name, cpu, rss=1024, read=10, kind="P"):
                data = dict(cpu1c=cpu, rss_kb=rss, rd_kb=read, wr_kb=0, rchar_kb=20, wchar_kb=0)
                rows.append((sid, part, cycle, 946684800000 + cycle * 1000, kind, pid, name, "test", 1, json.dumps(data)))
            add(a, 0, 0, 1, "app", 10)
            add(a, 0, 0, 2, "app", 20)
            add(a, 0, 1, 1, "app", 50)
            add(a, 1, 0, 3, "app", 100)
            add(b, 0, 0, 99, "app", 120, rss=4096, read=30)
            add(a, 0, 0, 4, "gone", 10)
            add(b, 0, 0, 5, "new", 10)
            add(a, 0, 0, 6, "missing", None)
            add(b, 0, 0, 7, "missing", 20)
            add(a, 0, 0, 8, "zero", 0)
            add(b, 0, 0, 9, "zero", 10)
            add(a, 0, 0, 10, "duplicate", 5)
            add(a, 0, 0, 10, "duplicate", 5)
            add(b, 0, 0, 11, "duplicate", 10)
            self.store._insert(db, rows)
        result = compare_sessions(self.store, a, b)
        processes = {p["name"]: p for p in result["processes"]}
        cpu = processes["app"]["metrics"]["cpu1c"]
        self.assertEqual(cpu["baseline_count"], 3)
        self.assertEqual(cpu["statistics"]["avg"], dict(baseline=60, target=120, delta=60, percent=100))
        self.assertEqual(cpu["statistics"]["p95"]["baseline"], 100)
        self.assertEqual(processes["app"]["metrics"]["rd_kb"]["statistics"]["total"]["baseline"], 40)
        self.assertEqual(processes["app"]["baseline"]["pids"], [1, 2, 3])
        self.assertEqual(processes["gone"]["status"], "baseline_only")
        self.assertEqual(processes["new"]["status"], "target_only")
        for name in ("gone", "new", "missing", "duplicate"):
            self.assertIsNone(processes[name]["metrics"]["cpu1c"]["statistics"]["avg"]["delta"])
        self.assertEqual(processes["zero"]["metrics"]["cpu1c"]["statistics"]["avg"]["delta"], 10)
        self.assertIsNone(processes["zero"]["metrics"]["cpu1c"]["statistics"]["avg"]["percent"])
        self.assertEqual(result["baseline"]["duration_seconds"], 1)
        self.assertEqual(result["io"]["rd_kb"]["baseline_count"], 2)
        scoped = compare_sessions(self.store, a, b, 0, 0)
        app = next(p for p in scoped["processes"] if p["name"] == "app")
        self.assertEqual(app["metrics"]["cpu1c"]["statistics"]["avg"]["baseline"], 40)
        json.dumps(result, allow_nan=False)

    def test_comparison_system_memory_sources(self):
        from perf_compare import compare_sessions
        a = self.import_sample()["id"]
        b = self.import_sample(SAMPLE.replace("42.04", "50.04"))["id"]
        result = compare_sessions(self.store, a, b)
        self.assertAlmostEqual(result["system"]["cpu_total"]["statistics"]["avg"]["delta"], 8)
        self.assertEqual(result["system"]["mem_used_mb"]["statistics"]["avg"]["baseline"], 5399)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.source_format','top','$.mem_used_mb',123) WHERE session=? AND kind='S'", (b,))
        result = compare_sessions(self.store, a, b)
        memory = result["system"]["mem_used_mb"]
        self.assertTrue(memory["comparable"])
        self.assertEqual(memory["label"], "已用内存")
        self.assertEqual(memory["statistics"]["avg"]["target"], 123)
        self.assertEqual(memory["statistics"]["avg"]["delta"], 123 - 5399)
        remaining = result["system"]["mem_remaining_mb"]
        self.assertEqual(remaining["statistics"]["avg"]["baseline"], 9326)
        self.assertEqual(remaining["statistics"]["avg"]["target"], 14725 - 123)
        self.assertEqual(remaining["statistics"]["avg"]["delta"], 5399 - 123)
        percent = result["system"]["mem_percent"]["statistics"]["avg"]
        self.assertAlmostEqual(percent["delta"], -35.83)
        self.assertNotIn("mem_free_mb", result["system"])
        self.assertNotIn("mem_avail_mb", result["system"])
        self.assertTrue(any("差值仅供参考" in warning for warning in result["warnings"]))

    def test_comparison_memory_derived_before_statistics(self):
        from perf_compare import compare_sessions
        sample = "\n".join(SAMPLE.splitlines()[0].replace("946684800123", str(946684800123 + i * 1000))
                           for i in range(3)) + "\n"
        a = self.import_sample(sample)["id"]
        b = self.import_sample(sample.replace("42.04", "50.04"))["id"]
        with self.store.connect() as db:
            for sid, source in ((a, "top"), (b, "sysmonitor")):
                rows = db.execute("SELECT id,data FROM records WHERE session=? AND kind='S' ORDER BY cycle", (sid,)).fetchall()
                for row, total, used in zip(rows, (100, 200, 300), (80, 30, 250)):
                    data = json.loads(row["data"])
                    data.update(source_format=source, mem_total_mb=total, mem_used_mb=used)
                    data.pop("mem_free_mb", None)
                    data.pop("mem_avail_mb", None)
                    db.execute("UPDATE records SET data=? WHERE id=?", (json.dumps(data), row["id"]))
        result = compare_sessions(self.store, a, b)
        remaining = result["system"]["mem_remaining_mb"]
        self.assertEqual(remaining["baseline_count"], 3)
        self.assertEqual(remaining["target_count"], 3)
        for stat, expected in (("avg", 80), ("p95", 170), ("max", 170)):
            self.assertEqual(remaining["statistics"][stat]["baseline"], expected)
            self.assertEqual(remaining["statistics"][stat]["target"], expected)
            self.assertEqual(remaining["statistics"][stat]["delta"], 0)
        self.assertNotEqual(remaining["statistics"]["p95"]["target"],
                            result["system"]["mem_total_mb"]["statistics"]["p95"]["target"] -
                            result["system"]["mem_used_mb"]["statistics"]["p95"]["target"])

    def test_comparison_memory_missing_and_fallback(self):
        from perf_compare import compare_sessions
        a = self.import_sample()["id"]
        b = self.import_sample(SAMPLE.replace("42.04", "50.04"))["id"]
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.source_format','top','$.mem_free_mb',9326,'$.mem_used_mb',NULL) WHERE session=? AND kind='S'", (a,))
        result = compare_sessions(self.store, a, b)
        self.assertEqual(result["system"]["mem_used_mb"]["statistics"]["avg"]["baseline"], 5399)
        self.assertEqual(result["system"]["mem_remaining_mb"]["statistics"]["avg"]["baseline"], 9326)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.mem_free_mb',NULL) WHERE session=? AND kind='S'", (a,))
            db.execute("UPDATE records SET data=json_set(data,'$.mem_total_mb',NULL) WHERE session=? AND kind='S'", (b,))
        result = compare_sessions(self.store, a, b)
        for field in ("mem_remaining_mb", "mem_percent"):
            self.assertEqual(result["system"][field]["baseline_count"], 0)
            self.assertEqual(result["system"][field]["target_count"], 0)
            self.assertIsNone(result["system"][field]["statistics"]["avg"]["delta"])
        json.dumps(result, allow_nan=False)

    def test_comparison_process_memory_sources_without_system(self):
        from perf_compare import compare_sessions
        process_line = SAMPLE.splitlines()[1] + "\n"
        sample = process_line + process_line.replace("946684800123", "946684801123")
        for sources_a, sources_b in (
            (("sysmonitor", "sysmonitor"), ("sysmonitor", "sysmonitor")),
            (("top", "top"), ("top", "top")),
            (("sysmonitor", "sysmonitor"), ("top", "top")),
            (("top", "top"), ("sysmonitor", "sysmonitor")),
            (("sysmonitor", "top"), ("sysmonitor", "top")),
            (("sysmonitor", "sysmonitor"), ("sysmonitor", "top")),
        ):
            with self.subTest(baseline=sources_a, target=sources_b):
                a = self.import_sample(sample)["id"]
                b = self.import_sample(sample.replace(",5589,", ",5590,"))["id"]
                with self.store.connect() as db:
                    for sid, sources in ((a, sources_a), (b, sources_b)):
                        rows = db.execute("SELECT id FROM records WHERE session=? AND kind='P' ORDER BY id", (sid,)).fetchall()
                        self.assertEqual(len(rows), 2)
                        for row, source in zip(rows, sources):
                            db.execute("UPDATE records SET data=json_set(data,'$.source_format',?,'$.rss_kb',?) WHERE id=?",
                                       (source, 1024 if sid == a else 1536, row["id"]))
                result = compare_sessions(self.store, a, b)
                self.assertEqual(result["baseline"]["formats"], [])
                process = result["processes"][0]
                self.assertEqual(process["baseline"]["formats"], sorted(set(sources_a)))
                self.assertEqual(process["target"]["formats"], sorted(set(sources_b)))
                memory = process["metrics"]["rss_kb"]
                self.assertTrue(memory["comparable"])
                self.assertEqual(memory["baseline_count"], 2)
                self.assertEqual(memory["target_count"], 2)
                for stat in ("avg", "p95", "p99", "max"):
                    self.assertEqual(memory["statistics"][stat],
                                     dict(baseline=1024, target=1536, delta=512, percent=50))
                self.assertEqual(process["metrics"]["cpu1c"]["statistics"]["avg"]["delta"], 0)
                self.assertTrue(any("仍计算数值差异并纳入内存排名" in w for w in result["warnings"]))
                with self.store.connect() as db:
                    db.execute("UPDATE records SET data=json_set(data,'$.rss_kb',0) WHERE session=?", (a,))
                zero = compare_sessions(self.store, a, b)["processes"][0]["metrics"]["rss_kb"]
                self.assertEqual(zero["statistics"]["avg"]["delta"], 1536)
                self.assertIsNone(zero["statistics"]["avg"]["percent"])
                with self.store.connect() as db:
                    db.execute("UPDATE records SET data=json_set(data,'$.rss_kb',NULL) WHERE session=?", (a,))
                missing = compare_sessions(self.store, a, b)["processes"][0]["metrics"]["rss_kb"]
                self.assertEqual(missing["baseline_count"], 0)
                self.assertIsNone(missing["statistics"]["avg"]["baseline"])
                self.assertIsNone(missing["statistics"]["avg"]["delta"])
                self.assertIsNone(missing["statistics"]["avg"]["percent"])

    def test_report_system_overview_single_core_and_memory(self):
        from perf_report_data import build_report_data
        from perf_report_ui import prepare_display
        from perf_report import render_report

        # S-only logs use per-sample platform capacity, not process ratios.
        rows = [f"S,{946684800000 + i * 30000},7,{i},20,10,2,3,{1000 - i},1000,999\n"
                for i in range(1, 101)]
        sid = self.import_sample("".join(rows))["id"]
        raw = build_report_data(self.store, sid)
        display = prepare_display(raw)
        system = display["systems"][0]
        metrics = system["metrics"]
        for field, expected in (("cpu_total", [760, 792, 800]), ("cpu_idle", [752, 784, 792]),
                                ("mem_used_mb", [95, 99, 100]), ("mem_total_mb", [1000] * 3),
                                ("mem_avail_mb", [994, 998, 999])):
            self.assertEqual(metrics[field]["count"], 100)
            self.assertEqual([metrics[field][k] for k in ("p95", "p99", "max")], expected)
        for field, expected in (("cpu_user", 20), ("cpu_sys", 10), ("cpu_iow", 2), ("cpu_irq", 3)):
            self.assertEqual(metrics[field]["avg"], expected * 8)
        self.assertEqual(metrics["cpu_total"]["unit"], "%")
        self.assertNotIn("core_evidence", system)
        self.assertEqual([t["count"] for t in system["cpu_exceedances"]["thresholds"]], [15, 5, 1])
        for point in system["series"]["points"]:
            self.assertEqual(point["cpu_idle"], point["cpu_capacity"] - point["cpu_total"])
            self.assertEqual(point["mem_used_mb"], point["mem_total_mb"] - point["mem_avail_mb"])
            self.assertEqual(point["mem_used_mb"] * 100, int(point["mem_used_mb"] * 100))
        self.assertIn("mem_percent", build_report_data(self.store, sid)["systems"][0]["metrics"])
        self.assertNotIn("mem_percent", metrics)
        self.assertEqual(prepare_display(display), display)
        html = render_report(self.store, sid)
        markup = ReportMarkup(html)
        payload = markup.payload()
        self.assertEqual(payload["systems"][0]["metrics"], metrics)
        for phrase in ("CPU 总占用", "单核满载为 100%", "irq+softirq", "MemTotal", "MemAvailable", "P95", "P99"):
            self.assertIn(phrase, html)
        self.assertNotIn("核数证据", html)
        from perf_report_ui import segment_html, time_label
        section = segment_html(display, system).split('</section>', 1)[0]
        from datetime import datetime
        start = datetime.fromtimestamp(946684830).strftime("%Y年%m月%d日 %H:%M:%S")
        end = datetime.fromtimestamp(946687800).strftime("%Y年%m月%d日 %H:%M:%S")
        header = html.split('<header>', 1)[1].split('</header>', 1)[0]
        self.assertIn('性能分析报告</h1><div class="collection-times">', header)
        self.assertIn("开始采集时间：" + start, header)
        self.assertIn("结束采集时间：" + end + "</span><span>采集时长：0h49m30s", header)
        self.assertEqual(html.count("开始采集时间："), 1)
        self.assertNotIn('<nav', html)
        self.assertNotIn('class="report-notes"', header)
        for removed in ('SYSMONITOR · OFFLINE PERFORMANCE', 'class="subtitle"',
                        'class="segment-heading"', '采集0小时'):
            self.assertNotIn(removed, html)
        self.assertNotIn("开始采集时间：", section)
        for removed in ("独立时段 · 时间回拨隔离", "全部周期", "系统样本", "进程名称（含 DP-only）", "存在活跃周期"):
            self.assertNotIn(removed, section)
        self.assertIn("内存指标", section)
        self.assertNotIn("单位</th>", section)
        total_row = section.split('>总内存</td>', 1)[1].split('</tr>', 1)[0]
        self.assertEqual(total_row.count('>—</td>'), 1)
        epoch = datetime.fromtimestamp(0).strftime("%Y年%m月%d日 %H:%M:%S")
        self.assertEqual(time_label({"cycle_axis": [[0, 0]]}),
                         f"开始采集时间：{epoch} · 结束采集时间：{epoch} · 采集时长：0h00m00s")
        missing = "开始采集时间：— · 结束采集时间：— · 采集时长：—"
        self.assertEqual(time_label({"cycle_axis": [[0, None], [1, float('inf')]]}), missing)
        self.assertEqual(time_label({"cycle_axis": []}), missing)
        end_long = datetime.fromtimestamp(90061.999).strftime("%Y年%m月%d日 %H:%M:%S")
        self.assertEqual(time_label({"cycle_axis": [[1, 90061999], [0, 0]]}),
                         f"开始采集时间：{epoch} · 结束采集时间：{end_long} · 采集时长：25h01m01s")
        capture_start = datetime(2026, 10, 25, 23, 3, 52).timestamp() * 1000
        capture_end = datetime(2026, 10, 26, 0, 17, 45).timestamp() * 1000
        self.assertEqual(time_label({"cycle_axis": [[0, capture_start], [1, capture_end]]}),
                         "开始采集时间：2026年10月25日 23:03:52 · 结束采集时间：2026年10月26日 00:17:45 · 采集时长：1h13m53s")
        from copy import deepcopy
        from perf_report_ui import render_document
        multiple = deepcopy(raw)
        second = deepcopy(multiple["systems"][0])
        second.update(id="system-second", segment=2, cycle_axis=[[0, 90061999]])
        multiple["systems"].append(second)
        multi_html = render_document(multiple)
        self.assertNotIn('采集段导航', multi_html)
        self.assertNotIn('采集段 2', multi_html)
        self.assertEqual(multi_html.count('开始采集时间：'), 1)
        self.assertIn('开始采集时间：' + end_long, multi_html.split('</header>', 1)[0])
        multiple["systems"] = []
        empty_html = render_document(multiple)
        self.assertIn('开始采集时间：—', empty_html)
        self.assertIn('结束采集时间：—', empty_html)
        self.assertNotIn('<nav', empty_html)

    def test_report_overview_without_cpu_card_preserves_charts_and_tables(self):
        from copy import deepcopy
        from perf_report_data import build_report_data
        from perf_report_ui import CSS, prepare_display, segment_html

        data = prepare_display(build_report_data(self.store, self.import_sample()["id"]))
        for value in (0, 69.99, 70, 79.99, 80, 80.01, 100, None):
            with self.subTest(value=value):
                system = deepcopy(data["systems"][0])
                system["metrics"]["cpu_total"]["avg"] = value
                original_metrics = deepcopy(system["metrics"])
                html = segment_html(data, system)
                overview = html.split('<section class="panel overview">', 1)[1].split('</section>', 1)[0]
                self.assertNotIn('overview-primary', html)
                self.assertNotIn('stat-item', overview)
                self.assertNotIn('均值卡', html)
                self.assertIn('<h3>整体概览</h3>', overview)
                self.assertNotIn('<h4>CPU总占用</h4>', overview)
                self.assertNotIn('class="charts"', overview)
                order = [overview.index(text) for text in
                         ('data-chart="system-cpu"', 'CPU指标',
                          'data-chart="memory"', '内存指标', '查看统计口径与图表说明')]
                self.assertEqual(order, sorted(order))
                self.assertEqual(overview.count('class="data-table"'), 2)
                cpu_table = overview.split('data-table="overview-cpu"', 1)[1].split('</table>', 1)[0]
                self.assertEqual(re.findall(r'<th scope="col">(.*?)</th>', cpu_table),
                                 ['CPU指标', '均值', 'P95', '峰值'])
                self.assertEqual(cpu_table.count('<td'), 24)
                rows = re.findall(r'<tr>(.*?)</tr>', cpu_table.split('<tbody>', 1)[1])
                expected_fields = ('cpu_total', 'cpu_user', 'cpu_sys', 'cpu_iow', 'cpu_irq', 'cpu_idle')
                self.assertEqual(len(rows), len(expected_fields))
                for row, field in zip(rows, expected_fields):
                    metric = system['metrics'][field]
                    self.assertIn(metric['label'], row)
                    expected = [metric['label'], metric.get('avg'), metric.get('p95'), metric.get('max')]
                    actual = re.findall(r'data-sort="([^"]*)"', row)
                    self.assertEqual(actual[0], expected[0])
                    self.assertEqual([None if v == '' else float(v) for v in actual[1:]], expected[1:])
                for label in ('最小', '最大', 'P99', '有效样本'):
                    self.assertNotIn(label, cpu_table)
                self.assertIn('data-sort="' + ('0' if value is not None and float(value) == 0 else (str(float(value)) if value is not None else '')) + '"', cpu_table)
                memory_table = overview.split('data-table="overview-memory"', 1)[1].split('</table>', 1)[0]
                self.assertEqual(re.findall(r'<th scope="col">(.*?)</th>', memory_table),
                                 ['内存指标', '均值', 'P95', '峰值'])
                self.assertEqual(memory_table.count('<td'), 12)
                memory_rows = re.findall(r'<tr>(.*?)</tr>', memory_table.split('<tbody>', 1)[1])
                memory_metrics = [(field, metric) for field, metric in system['metrics'].items()
                                  if field.startswith('mem')]
                self.assertEqual(len(memory_rows), 3)
                self.assertEqual(len(memory_metrics), 3)
                self.assertEqual({metric['label'] for _, metric in memory_metrics},
                                 {'总内存', '空闲内存', '已使用内存'})
                for row, (field, metric) in zip(memory_rows, memory_metrics):
                    expected = [metric['label'], metric.get('avg'),
                                metric.get('p95') if field != 'mem_total_mb' else None,
                                metric.get('max')]
                    self.assertEqual(re.findall(r'data-sort="([^"]*)"', row),
                                     ['' if v is None else str(v) for v in expected])
                for label in ('最小', '最大', 'P99', '有效样本'):
                    self.assertNotIn(label, memory_table)
                self.assertIn('<details class="overview-notes"><summary>查看统计口径与图表说明</summary>', overview)
                self.assertIn('缺失不补零。</p></details>', overview)
                self.assertEqual(system["metrics"], original_metrics)
        self.assertNotIn('.overview-primary', CSS)

    def test_report_primary_modules_open_before_collapsed_modules(self):
        from perf_report import render_report

        report = render_report(self.store, self.import_sample()["id"])
        self.assert_report(report)
        expanded_titles = ("全进程分析", "关注进程",
                           "关联进程分析")

        class FoldMarkup(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.modules = []
                self.notes = 0

            def handle_starttag(parser, tag, attrs):
                attrs = dict(attrs)
                if tag == "details" and attrs.get("class") != "panel":
                    self.assertNotIn("open", attrs)
                if tag == "section" and "overview" in attrs.get("class", "").split():
                    parser.overview = True
                if tag == "summary":
                    self.assertEqual(parser.stack[-1][0], "details")
                if tag == "p" and attrs.get("class") == "note":
                    # The no-JavaScript warning must remain immediately visible.
                    if not any(t == "noscript" for t, _ in parser.stack):
                        self.assertTrue(any(t == "details" and a.get("class") in
                                            ("overview-notes", "report-notes")
                                            for t, a in parser.stack))
                        parser.notes += 1
                if tag not in ("meta", "input", "br", "hr", "link", "img"):
                    parser.stack.append((tag, attrs))

            def handle_endtag(parser, tag):
                self.assertTrue(parser.stack, tag)
                self.assertEqual(parser.stack.pop()[0], tag)

            def handle_data(parser, text):
                if parser.stack and parser.stack[-1][0] in ("h4", "th", "summary"):
                    if "单核" in text:
                        self.assertTrue(any(
                            (t == "section" and a.get("class") == "panel overview") or
                            (t == "div" and a.get("data-table") == "cpu-exceedances"
                             and parser.stack[-1][0] == "th"
                             and text == "当时全进程 CPU 前5名 · 单核 %") or
                            (t == "div" and a.get("data-table") == "cpu-peaks"
                             and parser.stack[-1][0] == "th") or
                            (t == "div" and a.get("data-table") == "cpu-drops"
                             and parser.stack[-1][0] == "th")
                            for t, a in parser.stack))
                    self.assertNotIn("RSS", text)
                if parser.stack and parser.stack[-1][0] == "summary":
                    if parser.stack[-2][1].get("class") == "panel":
                        parser.modules.append(text)
                        self.assertEqual("open" in parser.stack[-2][1], text in expanded_titles)

        markup = FoldMarkup()
        markup.feed(report)
        markup.close()
        self.assertEqual(markup.stack, [])
        self.assertTrue(markup.overview)
        self.assertGreaterEqual(markup.notes, 8)  # 顶部口径说明已移除，模块内说明保留。
        self.assertEqual(markup.modules, [
            *expanded_titles,
            "峰值分析 · 谷底到峰顶与峰顶到谷底",
            "CPU 超标分析 · 整机超过85%",
            "CPU Top30 · 全量有效均值", "CPU 峰值 Top30 · 趋势", "内存均值 Top30",
            "物理 / 逻辑 IO · 有效增量及累计", "统计口径与数据来源",
        ])

    def test_report_fold_toggle_initializes_and_resizes_charts(self):
        source = Path("report_assets/report.js").read_text(encoding="utf-8")
        lifecycle = source[source.index("  function resizeVisible("):].rsplit("})();", 1)[0]
        harness = """
const assert = require('node:assert/strict');
const events = {}, callbacks = {};
const fold = {open:false, addEventListener:(event, fn)=>events[event]=fn,
  contains:node=>node===chartNode};
const chartNode = {getClientRects:()=>fold.open?[{}]:[],
  get clientWidth(){return fold.open?600:0;}};
const hiddenNode = {getClientRects:()=>[], clientWidth:0};
const instances = new Map([[chartNode,{chart:null}],[hiddenNode,{chart:null}]]);
let initialized=0, resized=0;
function activate(node,state) {
  initialized++; state.chart={resize:()=>resized++};
}
const document = {contains:()=>true, querySelectorAll:selector=>
  selector==='details'?[fold]:fold.open?[]:[fold]};
const window = {addEventListener:(event,fn)=>callbacks[event]=fn};
const requestAnimationFrame = fn=>fn(), cancelAnimationFrame = ()=>{};
"""
        checks = """
events.toggle();
assert.equal(initialized,0);
fold.open=true; events.toggle();
assert.equal(initialized,1);
assert.equal(resized,0);
fold.open=false; events.toggle();
fold.open=true; events.toggle();
assert.equal(initialized,1);
assert.equal(resized,1);
fold.open=false;
callbacks.beforeprint();
assert.equal(fold.open,true);
callbacks.afterprint();
assert.equal(fold.open,false);
assert.equal(instances.get(hiddenNode).chart,null);
"""
        self.run_report_script(harness + lifecycle + checks)

    def test_report_chart_fullscreen_lifecycle(self):
        source = (Path(__file__).parent / "report_assets/report.js").read_text(encoding="utf-8")
        fullscreen = source[source.index("  function setupChartFullscreen() {"):
                            source.index("  // Yield to the main thread between heavy initialization chunks")]
        activate = source[source.index("  function activate(node, state) {"):
                          source.index("  function draw(node, option) {")]
        harness = """
const assert = require('node:assert/strict');
class Target {
  constructor() { this.events = new Map(); }
  addEventListener(type, fn) {
    if (!this.events.has(type)) this.events.set(type, []);
    this.events.get(type).push(fn);
  }
  emit(type, props = {}) {
    const event = {defaultPrevented:false, ...props,
      preventDefault() { this.defaultPrevented = true; }};
    for (const fn of this.events.get(type) || []) fn(event);
    return event;
  }
}
class Element extends Target {
  constructor(tag) {
    super(); this.tagName = tag; this.parentNode = null; this.children = [];
    this.attributes = new Map(); this.style = {}; this.dataset = {}; this.textContent = '';
    this.classes = new Set();
    this.classList = {add:name=>this.classes.add(name), remove:name=>this.classes.delete(name),
      contains:name=>this.classes.has(name)};
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  removeAttribute(name) { this.attributes.delete(name); }
  remove() {
    if (this.parentNode) {
      const siblings = this.parentNode.children;
      siblings.splice(siblings.indexOf(this), 1); this.parentNode = null;
    }
  }
  append(...nodes) {
    for (const node of nodes) { node.remove(); node.parentNode = this; this.children.push(node); }
  }
  before(node) {
    assert.ok(this.parentNode, 'before needs an attached node');
    node.remove(); node.parentNode = this.parentNode;
    this.parentNode.children.splice(this.parentNode.children.indexOf(this), 0, node);
  }
  replaceWith(node) { this.before(node); this.remove(); }
  get isConnected() { return this === document.body || !!this.parentNode?.isConnected; }
  focus(options) {
    assert.ok(this.isConnected, 'must not focus a detached element');
    this.focusOptions = options; document.activeElement = this;
  }
  getClientRects() { return this.isConnected ? [{}] : []; }
  get clientWidth() { return this.isConnected ? 800 : 0; }
  get clientHeight() { return this.isConnected ? 400 : 0; }
  getBoundingClientRect() { return {height:this.clientHeight}; }
}
const document = new Target(), window = new Target();
window.scrollX = 12; window.scrollY = 321;
window.scrollTo = ({left, top, behavior}) => {
  assert.equal(behavior, 'instant');
  window.scrollX = left; window.scrollY = top;
};
document.body = new Element('body');
document.createElement = tag => new Element(tag);
document.createComment = text => { const node = new Element('#comment'); node.textContent = text; return node; };
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) cls.split(' ').forEach(name => node.classList.add(name));
  return node;
}
function descendants(root) { return root.children.flatMap(node => [node, ...descendants(node)]); }
document.querySelectorAll = selector => {
  const matchers = selector.split(',').map(part => {
    switch (part.trim()) {
      case '[data-chart^="overlay-"]': return node => node.getAttribute('data-chart')?.startsWith('overlay-');
      case '[data-chart="cpu-peaks"]': return node => node.getAttribute('data-chart') === 'cpu-peaks';
      case '[data-chart]': return node => node.getAttribute('data-chart') !== null;
      case '.overview > .chart': return node => node.classList.contains('chart') &&
        node.parentNode?.classList.contains('overview');
      case '.combination > .chart': return node => node.classList.contains('chart') &&
        node.parentNode?.classList.contains('combination');
      default: throw new Error('Unsupported selector: ' + part);
    }
  });
  return descendants(document.body).filter(node => matchers.some(match => match(node)));
};
const frames = [];
const requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
function flushFrames() { while (frames.length) frames.shift()(); }
const instances = new Map(), initialized = [];
function makeChart() {
  return {actions:[], resizes:0, options:[],
    interaction:{legend:{CPU:false, memory:true}, dataZoom:{start:25, end:75}},
    dispatchAction(action) { assert.deepEqual(action, {type:'hideTip'}); this.actions.push(action); },
    resize() { this.resizes++; },
    setOption(...args) { this.options.push(args); },
    dispose() { assert.fail('fullscreen must not dispose charts'); }};
}
const echarts = {init(node) { const chart = makeChart(); initialized.push({node, chart}); return chart; }};
"""
        checks = """
const previousFocus = el('button', 'outside'), standard = el('section'), compact = el('div', null, 'combination');
document.body.append(previousFocus, standard, compact);
const standardBefore = el('p'), standardNode = el('div', null, 'chart'), standardAfter = el('p');
standardNode.id = 'segment-overlay-cpu';
standardNode.setAttribute('data-chart', 'overlay-cpu');
standardNode.setAttribute('aria-label', 'CPU 全进程');
standard.append(standardBefore, standardNode, standardAfter);
const compactBefore = el('p'), compactNode = el('div', null, 'chart'), compactAfter = el('p');
compactNode.id = 'compact-memory';
compactNode.setAttribute('data-chart', 'memory');
compact.append(compactBefore, compactNode, compactAfter);
// ordinaryChart now also matches [data-chart] and gets a shell; nestedChart (no data-chart) remains a negative control.
const ordinaryChart = el('div', null, 'chart'), nested = el('div'), nestedChart = el('div', null, 'chart');
ordinaryChart.setAttribute('data-chart', 'cpu');
standard.append(ordinaryChart); compact.append(nested); nested.append(nestedChart);
const initialChart = makeChart(), standardState = {chart:initialChart, option:{series:['CPU']}};
const lazyOption = {series:['memory']}, compactState = {chart:null, option:lazyOption};
instances.set(standardNode, standardState); instances.set(compactNode, compactState);
const overview = el('section', null, 'overview');
document.body.append(overview);
const overviewFixtures = ['CPU', '内存'].map((title, index) => {
  const node = el('div', null, 'chart');
  node.id = 'overview-' + index;
  node.setAttribute('data-chart', index ? 'memory' : 'system-cpu');
  node.setAttribute('aria-label', title);
  overview.append(el('h3'), node, el('table'));
  instances.set(node, {chart:makeChart(), option:{series:[title]}});
  return {node, parent:overview, title};
});
const peakPanel = el('details'), peakNode = el('div', null, 'chart');
peakNode.id = 'segment-cpu-peaks';
peakNode.setAttribute('data-chart', 'cpu-peaks');
peakNode.setAttribute('aria-label', '系统 CPU 突增');
peakPanel.append(el('summary'), peakNode); document.body.append(peakPanel);
instances.set(peakNode, {chart:makeChart(), option:{series:['peaks']}});
overviewFixtures.push({node:peakNode, parent:peakPanel, title:'系统 CPU 突增'});
const originalInteraction = JSON.parse(JSON.stringify(initialChart.interaction));
document.body.style.overflow = 'scroll'; document.body.scrollTop = 321;
previousFocus.focus();
setupChartFullscreen();
assert.equal(initialized.length, 0, 'setup must keep hidden charts lazy');
assert.equal(frames.length, 0);
assert.equal(compactState.chart, null);
assert.equal(ordinaryChart.parentNode.classList.contains('chart-shell'), true);
assert.equal(nestedChart.parentNode, nested);
const fixtures = [
  {node:standardNode, parent:standard, title:'CPU 全进程'},
  {node:compactNode, parent:compact, title:'全进程图表'},
  ...overviewFixtures
];
for (const fixture of fixtures) {
  fixture.shell = fixture.node.parentNode;
  const toolbar = fixture.shell.children[0];
  fixture.button = toolbar.children[1];
  assert.ok(fixture.shell.classList.contains('chart-shell'));
  assert.ok(toolbar.classList.contains('chart-toolbar'));
  assert.equal(toolbar.children[0].textContent, fixture.title);
  assert.equal(fixture.shell.getAttribute('aria-label'), fixture.title);
  assert.equal(fixture.button.type, 'button');
  assert.equal(fixture.button.getAttribute('aria-controls'), fixture.node.id);
  assert.equal(fixture.button.getAttribute('aria-expanded'), 'false');
  assert.equal(fixture.button.textContent, '全屏查看');
  assert.equal(fixture.shell.children[1], fixture.node);
  fixture.originalChildren = [...fixture.parent.children];
}
const originalBody = [...document.body.children];
const [a, b] = fixtures;
function assertEntered(fixture) {
  const {shell, button, node, parent, originalChildren} = fixture;
  assert.equal(shell.parentNode, document.body);
  assert.ok(shell.classList.contains('is-fullscreen'));
  assert.equal(shell.getAttribute('role'), 'dialog');
  assert.equal(shell.getAttribute('aria-modal'), 'true');
  assert.equal(button.getAttribute('aria-expanded'), 'true');
  assert.equal(button.textContent, '退出全屏（Esc）');
  assert.equal(node.parentNode, shell, 'move the original node, never clone it');
  assert.equal(document.body.style.overflow, 'hidden');
  assert.equal(document.activeElement, button);
  assert.deepEqual(button.focusOptions, {preventScroll:true});
  const anchorIndex = originalChildren.indexOf(shell);
  assert.ok(parent.children[anchorIndex].classList.contains('chart-placeholder'));
  assert.equal(parent.children[anchorIndex].style.height, '400px');
  assert.equal(parent.children[anchorIndex].getAttribute('aria-hidden'), 'true');
  assert.deepEqual(parent.children.filter((_, i) => i !== anchorIndex),
    originalChildren.filter((_, i) => i !== anchorIndex));
}
function assertRestored(fixture) {
  assert.deepEqual(fixture.parent.children, fixture.originalChildren);
  assert.equal(fixture.node.parentNode, fixture.shell);
  assert.equal(fixture.shell.classList.contains('is-fullscreen'), false);
  assert.equal(fixture.shell.getAttribute('role'), null);
  assert.equal(fixture.shell.getAttribute('aria-modal'), null);
  assert.equal(fixture.button.getAttribute('aria-expanded'), 'false');
  assert.equal(fixture.button.textContent, '全屏查看');
}
function assertPageRestored() {
  fixtures.forEach(assertRestored);
  assert.deepEqual(document.body.children, originalBody);
  assert.equal(document.body.style.overflow, 'scroll');
  assert.equal(document.body.scrollTop, 321);
  assert.equal(window.scrollX, 12);
  assert.equal(window.scrollY, 321);
  assert.equal(document.activeElement, previousFocus);
  assert.deepEqual(previousFocus.focusOptions, {preventScroll:true});
}
// Enter/exit by the same button: resize on the next frame without resetting user state.
assert.equal(document.emit('keydown', {key:'Escape'}).defaultPrevented, false);
a.button.emit('click'); assertEntered(a);
assert.equal(initialChart.resizes, 0);
assert.equal(frames.length, 1);
flushFrames();
assert.equal(initialChart.resizes, 1);
assert.equal(initialChart.actions.length, 1);
window.scrollX = 0; window.scrollY = 0; // Simulate a viewport shift while fullscreen.
a.button.emit('click'); assertPageRestored();
assert.equal(initialChart.resizes, 1);
flushFrames();
assert.equal(initialChart.resizes, 2);
assert.equal(initialChart.actions.length, 2);
assert.equal(instances.get(standardNode), standardState);
assert.equal(standardState.chart, initialChart);
assert.deepEqual(initialChart.interaction, originalInteraction);
assert.deepEqual(initialChart.options, [], 'existing charts must never call setOption');
assert.equal(initialized.length, 0, 'existing charts must not be reinitialized');
// Compact selector and lazy initialization use the shipped activate(), only once.
b.button.emit('click'); assertEntered(b);
assert.equal(compactState.chart, null);
flushFrames();
assert.equal(initialized.length, 1);
assert.equal(initialized[0].node, compactNode);
const lazyChart = compactState.chart;
assert.equal(initialized[0].chart, lazyChart);
assert.equal(compactNode.dataset.ready, 'true');
assert.deepEqual(lazyChart.options, [[lazyOption, true]]);
assert.equal(lazyChart.options[0][0], lazyOption);
assert.equal(document.emit('keydown', {key:'Enter'}).defaultPrevented, false);
assertEntered(b);
previousFocus.focus();
assert.equal(document.emit('keydown', {key:'Tab'}).defaultPrevented, true);
assert.equal(document.activeElement, b.button);
assert.equal(document.emit('keydown', {key:'Tab', shiftKey:true}).defaultPrevented, true);
assert.equal(document.activeElement, b.button);
assert.equal(document.emit('keydown', {key:'Escape'}).defaultPrevented, true);
assertPageRestored(); flushFrames();
assert.equal(lazyChart.resizes, 1);
assert.equal(lazyChart.actions.length, 1);
b.button.emit('click'); assertEntered(b); flushFrames();
b.button.emit('click'); assertPageRestored(); flushFrames();
assert.equal(compactState.chart, lazyChart);
assert.equal(initialized.length, 1);
assert.equal(lazyChart.options.length, 1);
assert.equal(lazyChart.resizes, 3);
// Switching before RAF runs must restore the first location and leave only one dialog.
a.button.emit('click'); assertEntered(a);
b.button.emit('click'); assertEntered(b); assertRestored(a);
assert.equal(descendants(document.body).filter(node => node.classList.contains('is-fullscreen')).length, 1);
flushFrames();
assert.equal(document.body.style.overflow, 'hidden');
assert.equal(document.emit('keydown', {key:'Escape'}).defaultPrevented, true);
assertPageRestored(); flushFrames();
// Overview CPU and memory preserve interaction state across both exit routes.
for (const fixture of overviewFixtures) {
  const state = instances.get(fixture.node), chart = state.chart;
  for (const escape of [false, true]) {
    const resizes = chart.resizes;
    fixture.button.emit('click'); assertEntered(fixture); flushFrames();
    assert.equal(chart.resizes, resizes + 1);
    if (escape) assert.equal(document.emit('keydown', {key:'Escape'}).defaultPrevented, true);
    else fixture.button.emit('click');
    assertPageRestored(); flushFrames();
    assert.equal(chart.resizes, resizes + 2);
    assert.equal(instances.get(fixture.node), state);
    assert.equal(state.chart, chart);
    assert.deepEqual(chart.interaction, originalInteraction);
    assert.deepEqual(chart.options, []);
  }
}
// Printing exits every chart variant synchronously, restoring DOM before print layout.
for (const fixture of fixtures) {
  fixture.button.emit('click'); assertEntered(fixture); flushFrames();
  const chart = instances.get(fixture.node).chart, resizes = chart.resizes;
  window.emit('beforeprint'); assertPageRestored();
  assert.equal(chart.resizes, resizes);
  flushFrames(); assert.equal(chart.resizes, resizes + 1);
  window.emit('beforeprint');
  assert.equal(document.emit('keydown', {key:'Escape'}).defaultPrevented, false);
  assert.equal(frames.length, 0, 'inactive exits must be no-ops');
}
// A removed prior focus target must not throw on exit; an absent chart state is harmless.
const detachedFocus = el('button'); document.body.append(detachedFocus); detachedFocus.focus();
instances.delete(compactNode);
b.button.emit('click'); assertEntered(b); flushFrames();
detachedFocus.remove();
window.emit('beforeprint'); flushFrames(); assertRestored(b);
assert.equal(document.body.style.overflow, 'scroll');
assert.equal(document.body.scrollTop, 321);
assert.deepEqual(document.body.children, originalBody);
assert.equal(document.activeElement, b.button);
assert.equal(initialized.length, 1);
assert.equal(standardState.chart, initialChart);
assert.deepEqual(initialChart.interaction, originalInteraction);
assert.deepEqual(initialChart.options, []);
assert.equal(lazyChart.options.length, 1);
assert.deepEqual(lazyChart.interaction, originalInteraction);
"""
        self.run_report_script(harness + activate + fullscreen + checks)

    def test_report_overview_chart_percentiles_and_time(self):
        source = Path("report_assets/report.js").read_text(encoding="utf-8")
        prefix = source[:source.index("  const observer =")]
        harness = """
const assert = require('node:assert/strict');
global.document = {
  getElementById: () => ({textContent: JSON.stringify({process_fields:[],full_cycle_schema:[],cycle_axis_schema:[]})}),
  documentElement: {classList:{add:()=>{}}}
};
"""
        checks = """
process.env.TZ = 'Asia/Shanghai';
assert.equal(timeLabel(Date.UTC(2026,8,20,13,7,59)), '21:07:59');
assert.equal(timeLabel(Date.UTC(2026,8,20,13,8,0)), '21:08:00');
assert.equal(timeLabel(Date.UTC(2026,8,20,16,0,1,999)), '00:00:01');
assert.equal(fullTimeLabel(Date.UTC(2026,8,20,16,0,1)), '2026-09-21 00:00:01');
assert.equal(timeLabel(0), '08:00:00');
process.env.TZ = 'America/New_York';
assert.equal(timeLabel(Date.UTC(2026,0,1,12)), '07:00:00');
assert.equal(timeLabel(Date.UTC(2026,6,1,12)), '08:00:00');
process.env.TZ = 'Asia/Shanghai';
assert.equal(timeLabel(null), '—');
assert.equal(timeLabel(NaN), '—');
assert.equal(timeLabel(1e20), '—');
const points = [
 {segment:0,cycle:1,ts:1000,cpu_total:10,_run_cpu_total:1},
 {segment:0,cycle:3,ts:3000,cpu_total:20,_run_cpu_total:1},
 {segment:0,cycle:4,ts:4000,cpu_total:30,_run_cpu_total:2},
 {segment:0,cycle:5,ts:null,cpu_total:40,_run_cpu_total:3}
];
const series = overviewSeries(points,'cpu_total',{p95:95,p99:99},'#ff6b6b','%',true);
assert.equal(series.length,2);
assert.deepEqual(series[0].data, [[1000,10],[3000,20]]);
assert.equal(series[0].lineStyle.width,2);
assert.equal(lineSeries(points,'cpu_total','CPU','red')[0].lineStyle.width,1.5);
assert.equal(series[0].markLine.lineStyle.width,1);
assert.equal(series[0].markLine.lineStyle.type,'dashed');
assert.deepEqual(series[0].markLine.data.map(x=>x.yAxis),[95,99]);
assert.equal(series[1].markLine,undefined);
assert.deepEqual(overviewSeries([], 'cpu_total', {p95:null,p99:null},'red','%',true),[]);
const memory = overviewSeries([{segment:0,cycle:1,ts:1000,mem_used_mb:50}],
 'mem_used_mb',{p95:900,p99:990},'green','MB',true);
assert.deepEqual(memory[0].markLine.data.map(x=>x.yAxis),[900,990]);
data.system_fields = ['cpu_total','cpu_user','cpu_sys','cpu_iow','cpu_irq','cpu_idle','mem_total_mb','mem_avail_mb','mem_used_mb'];
const overview = overviewOptions({series:{points:[{segment:0,cycle:1,ts:1000,
 ...Object.fromEntries(data.system_fields.map(f => [f,350]))}]},
 metrics:Object.fromEntries(data.system_fields.map(f => [f,{p95:80,p99:90}]))});
assert.deepEqual(Object.entries(overview.cpu.legend.selected).filter(([,v])=>v),[['CPU 总占用',true]]);
assert.equal(overview.cpu.series.length,6);
assert.equal(overview.cpu.yAxis.name,'单核 %');
assert.equal(overview.cpu.yAxis.splitLine.lineStyle.color,'#334155');
assert.deepEqual(overview.cpu.yAxis.splitLine,overview.memory.yAxis.splitLine);
assert.equal(overview.cpu.yAxis.max,undefined);
assert.deepEqual(overview.cpu.series[0].data,[[1000,350]]);
assert.deepEqual(overview.memory.legend.selected,{'已使用内存':true,'空闲内存':false});
assert.deepEqual(overview.memory.series.map(s=>s.name),['已使用内存','空闲内存']);
assert.equal(overview.memory.yAxis.name,undefined);
for (const s of overview.memory.series) assert.deepEqual(s.markLine.data.map(x=>x.yAxis),[80,90]);
assert.equal(overview.cpu.series.filter(s=>s.markLine).length,1);
data.system_fields = data.system_fields.map(f => f === 'mem_avail_mb' ? 'mem_free_mb' : f);
const topMemory = overviewOptions({series:{points:[{segment:0,cycle:1,ts:1000,
 mem_used_mb:7516,mem_free_mb:7209,mem_avail_mb:null}]},
 metrics:{mem_used_mb:{p95:7516,p99:7516},mem_free_mb:{p95:7209,p99:7209}}}).memory;
assert.deepEqual(topMemory.legend.selected,{'已使用内存':true,'空闲内存':false});
assert.deepEqual(topMemory.series.map(s=>s.name),['已使用内存','空闲内存']);
assert.deepEqual(topMemory.series[1].data,[[1000,7209]]);
assert.deepEqual(topMemory.series[1].markLine.data.map(x=>x.yAxis),[7209,7209]);
})();
"""
        self.run_report_script(harness + prefix + checks)

    def test_report_system_process_filter_markup_and_six_row_viewport(self):
        from perf_report_ui import grid

        names = ['[kworker/0:1]', ' [rcu_preempt] ', 'app[worker]', '[unfinished',
                 'worker]', '/system/bin/service', '[]', 'a-very-long-process-name',
                 'com.example.app', 'app.example[worker]', '[worker.0]',
                 '[unfinished.app', 'app.worker]', 'app。worker',
                 'jkc', 'jkc_worker', '  jkc-service ', 'jkc.example',
                 'worker_jkc', '[jkc_worker]', 'android.hardware.audio', ' android.app ',
                 '.hidden.worker', 'vendor.hardware.camera', 'vendorservice.app',
                 'androidservice.app', 'com.android.app', 'com.vendor.app',
                 'Android.app', 'Vendor.app', 'jkc.vendor.service',
                 ' com.android.phone ', 'com.android', 'com.androidservice',
                 'org.com.android.app', 'jkc.com.android', 'Com.android.app',
                 '/apex/com.android.runtime/bin/service', ' /system/bin/app.service ',
                 '/vendor/bin/hw/vendor.service', '/apex/com.androidservice',
                 '/apex/com.example/bin/service', '/system_ext/bin/app.service',
                 '/vendor_extra/bin/app.service', '/data/system/app.service',
                 'jkc/apex/com.android.service', '/System/bin/app.service']
        rows = [[n, name, '[other-column]'] for n, name in enumerate(names, 1)]
        markup = ReportMarkup(grid(['序号', '原始进程名', '其他'], rows,
                                   [str(n) for n in range(1, len(names) + 1)], True, 'all'))
        self.assertEqual(len(markup.processes), len(names))
        self.assertEqual([p['data-system-process'] for p in markup.processes],
                         ['true'] * 8 + ['false', 'false', 'true', 'false', 'false', 'true']
                         + ['false'] * 4 + ['true', 'true'] + ['true'] * 7 + ['false'] * 4
                         + ['true'] * 3 + ['false'] * 3 + ['true'] * 4 + ['false'] * 6)
        titles = [a['title'] for tag, a in markup.tags if tag == 'td' and 'title' in a]
        self.assertEqual(titles, [name.lstrip() for name in names])
        self.assertTrue(all('hidden' not in p for p in markup.processes))  # 无 JS 时保留全部行
        toggle, = [a for tag, a in markup.tags if a.get('class') == 'show-system-processes']
        self.assertEqual(toggle['type'], 'checkbox')
        self.assertNotIn('checked', toggle)
        other = grid(['序号', '原始进程名', '其他'], rows, role='io', searchable=True)
        self.assertNotIn('data-system-process', other)
        self.assertNotIn('show-system-processes', other)
        css = Path('report_assets/report.css').read_text(encoding='utf-8')
        self.assertIn('[data-table="all"] .scroll{max-height:289px}', css)
        self.assertIn('[data-table="all"] :is(th,td){height:41px;line-height:20px;padding:4px 6px;', css)
        self.assertIn('[data-table="all"] :is(th,td):nth-child(2){width:220px;min-width:180px;max-width:240px;white-space:normal;overflow-wrap:anywhere}', css)
        self.assertIn('[data-table="all"] :is(th,td):nth-child(3){width:104px;min-width:88px;max-width:120px;white-space:normal;overflow-wrap:anywhere}', css)
        self.assertIn('[data-table="all"] :is(th,td):first-child{width:44px;min-width:44px}', css)
        self.assertNotIn('[data-table="all"] :is(th,td):not(:nth-child(2)):not(:nth-child(3)){width:1%}', css)
        self.assertIn('[data-table="all"] th{min-width:60px;', css)
        self.assertIn('[data-table="all"] th button{width:100%;white-space:normal;line-height:16px}', css)
        self.assertIn('main{max-width:none}', css)
        self.assertIn('[data-table="all"] :is(th,td){text-align:center;vertical-align:middle}', css)
        self.assertIn('[data-table="all"] :is(th,td):nth-child(2){text-align:left}', css)
        self.assertIn('[data-table="all"] :is(th,td):not(:last-child){border-right:1px solid #99aacd40}', css)
        self.assertIn('.chart:is([data-chart="overlay-cpu"],[data-chart="overlay-rss"],[data-chart="overlay-io"]){height:clamp(240px,calc(100vh - 440px),360px)', css)
        self.assertNotIn('title=', other)
        special_name = '  com.example."worker"<&' + 'long' * 80
        special = grid(['序号', '原始进程名'], [[1, special_name]], role='all')
        cell, = [a for tag, a in ReportMarkup(special).tags if tag == 'td' and 'title' in a]
        self.assertEqual(cell['title'], special_name.lstrip())
        self.assertEqual(cell['data-sort'], special_name.lstrip())
        self.assertIn('&quot;worker&quot;&lt;&amp;', special)
        spaced = [[1, '  app worker', '  other']]
        trimmed = grid(['序号', '原始进程名', '其他'], spaced, role='all')
        self.assertIn('data-sort="app worker">app worker</td>', trimmed)
        self.assertIn('data-sort="  other">  other</td>', trimmed)
        self.assertEqual(spaced[0][1], '  app worker')
        self.assertIn('data-sort="  app worker">  app worker</td>',
                      grid(['序号', '原始进程名', '其他'], spaced, role='io'))

    def test_report_overlay_io_visibility_uses_segment_valid_samples(self):
        from copy import deepcopy
        from perf_report import render_report
        from perf_report_ui import IO_FIELDS, PROCESS_HEADERS, process_row, segment_html

        def assert_table(report, processes, has_io):
            table = report.split('data-table="all"', 1)[1].split('</table>', 1)[0]
            headers = re.findall(r'<th scope="col">(.*?)</th>', table)
            expected_headers = PROCESS_HEADERS if has_io else [
                '序号', '原始进程名', 'PID', 'CPU有效周期', 'CPU均值 %',
                'CPU P95 %', 'CPU峰值 %', 'CPU P95K KDMIPS',
                'CPU峰值K KDMIPS', '内存均值 MB', '内存 P95 MB', '内存峰值 MB', 'PID变化']
            self.assertEqual(headers, [h.replace('KB/周期', '').replace('KB', '').strip() if 'KB' in h else h for h in expected_headers])
            body_rows = re.findall(r'<tr\b[^>]*>(.*?)</tr>', table.split('<tbody>', 1)[1])
            self.assertEqual(len(body_rows), len(processes))
            for n, (p, row_html) in enumerate(zip(processes, body_rows), 1):
                cells = [attrs['data-sort'] for tag, attrs in ReportMarkup(row_html).tags
                         if tag == 'td']
                row = dict(zip(PROCESS_HEADERS, process_row(p, n)))
                self.assertEqual(cells, ['' if row[h] is None else ('0' if isinstance(row[h], (int, float)) and row[h] == 0 else str(row[h]))
                                         for h in expected_headers])

        html = render_report(self.store, self.import_sample()["id"])
        data = ReportMarkup(html).payload()
        system = data['systems'][0]
        foreign = deepcopy(data['processes'][0])
        foreign['segment'] = system['segment'] + 1
        for p in data['processes']:
            for field, _ in IO_FIELDS:
                p['metrics'][field] = {'count': 0, 'total': None}
        data['processes'].append(foreign)
        before = deepcopy(data)
        empty = segment_html(data, system)
        local_processes = [p for p in data['processes'] if p['segment'] == system['segment']]
        assert_table(empty, local_processes, False)
        self.assertNotIn('data-chart="overlay-io"', empty)
        self.assertNotIn('data-chart="merge-io"', empty)
        self.assertNotIn('<h4>合并 IO 增量</h4>', empty)
        self.assertNotIn('<h4>选中进程 IO 增量 KB/周期</h4>', empty)
        for role in ('overlay-cpu', 'overlay-rss', 'merge-cpu', 'merge-rss'):
            self.assertIn('data-chart="' + role + '"', empty)
        self.assertEqual(data, before)
        for field, _ in IO_FIELDS:
            with self.subTest(field=field):
                data['processes'][0]['metrics'][field] = {'count': 1, 'total': 0}
                valid_zero = segment_html(data, system)
                assert_table(valid_zero, local_processes, True)
                self.assertIn('data-chart="overlay-io"', valid_zero)
                self.assertIn('data-chart="merge-io"', valid_zero)
                self.assertIn('<h4>选中进程 IO 增量 KB/周期</h4>', valid_zero)
                data['processes'][0]['metrics'][field] = {'count': 0, 'total': None}

    def test_report_process_table_and_reference_curves(self):
        from perf_report import render_report
        from perf_report_ui import PROCESS_HEADERS, process_row

        html = render_report(self.store, self.import_sample()["id"])
        payload = ReportMarkup(html).payload()
        self.assertIn('</section><details class="panel" open><summary>全进程分析</summary>', html)
        self.assertLess(html.index('<div class="data-table" data-table="all"'), html.index("<summary>关注进程</summary>"))
        clear_buttons = [attrs for tag, attrs in ReportMarkup(html).tags
                         if tag == 'button' and attrs.get('class') == 'clear-selection']
        self.assertEqual(len(clear_buttons), len(payload['systems']))
        self.assertTrue(all(attrs.get('type') == 'button' for attrs in clear_buttons))
        self.assertIn('>取消全部勾选</button>', html)
        for role in ("overlay-cpu", "overlay-rss", "overlay-io"):
            self.assertLess(html.index('data-chart="' + role + '"'), html.index('<div class="data-table" data-table="all"'))
        self.assertEqual(PROCESS_HEADERS[:2], ["序号", "原始进程名"])
        self.assertEqual(PROCESS_HEADERS[-1], "PID变化")
        self.assertFalse(any("覆盖" in h or "最大并发" in h for h in PROCESS_HEADERS))
        for n, p in enumerate(payload["processes"], 1):
            row = process_row(p, n)
            self.assertEqual(len(row), len(PROCESS_HEADERS))
            self.assertEqual(row[:2], [n, p["name"]])
            self.assertEqual(row[-1], p["pid_changes"])
        for removed in ("状态", "单核均值 %", "单核P95 %", "单核P99 %", "单核峰值 %", "物理读累计 KB", "物理写累计 KB"):
            self.assertNotIn(removed, PROCESS_HEADERS)
        rss_column = PROCESS_HEADERS.index("内存峰值 MB")
        self.assertEqual(PROCESS_HEADERS[rss_column + 1:rss_column + 3], ["累计读 KB", "累计写 KB"])
        for p in payload["processes"]:
            cells = dict(zip(PROCESS_HEADERS, process_row(p, 1)))
            self.assertNotIn("CPU P99 %", cells)
            self.assertFalse(any("活跃" in header for header in cells))
            self.assertIn("p99", p["metrics"]["cpu1c"])
            self.assertEqual(cells["CPU P95 %"], p["metrics"]["cpu1c"]["p95"])
            self.assertEqual(cells["CPU峰值 %"], p["metrics"]["cpu1c"]["max"])
            for header, key in (("CPU P95K KDMIPS", "p95k"), ("CPU峰值K KDMIPS", "peakk")):
                expected = p["metrics"]["cpu1c"][key]
                if expected is None:
                    self.assertIsNone(cells[header])
                else:
                    self.assertAlmostEqual(cells[header], expected)
            for header, field in (("累计读 KB", "rd_kb"), ("累计写 KB", "wr_kb"),
                                  ("逻辑读累计 KB", "rchar_kb"), ("逻辑写累计 KB", "wchar_kb")):
                self.assertEqual(cells[header], p["metrics"][field]["total"])
        self.assertNotIn("不是整机实测 IO", html)
        merge_panel = html.split('<summary>关联进程分析</summary>', 1)[1]
        for role in ('merge-cpu', 'merge-rss', 'merge-io'):
            self.assertLess(merge_panel.index('data-chart="' + role + '"'),
                            merge_panel.index('class="merge-grid"'))
        merge_toggles = [attrs for tag, attrs in ReportMarkup(html).tags
                         if tag == 'input' and attrs.get('class') == 'merge-show-system-processes']
        self.assertEqual(len(merge_toggles), 1)
        self.assertNotIn('checked', merge_toggles[0])
        merge_add = [attrs for tag, attrs in ReportMarkup(html).tags
                     if tag == 'button' and attrs.get('class') == 'merge-add-overlay']
        self.assertEqual(len(merge_add), len(payload['systems']))
        self.assertTrue(all(attrs.get('type') == 'button' and 'disabled' in attrs for attrs in merge_add))
        self.assertIn('添加到全进程曲线', html)
        from perf_report_ui import CSS
        self.assertIn('.merge-grid :is(.candidate-list,.selected-list){height:164px}', CSS)
        self.assertIn('.candidate-list>label,.selected-list>div{height:41px;', CSS)
        self.assertEqual(html.count("IO 按本周期已采集 P 进程分别汇总物理读、物理写、逻辑读、逻辑写；"), 2)
        source = Path("report_assets/report.js").read_text(encoding="utf-8")
        prefix = source[:source.index("  // Yield to the main thread between heavy initialization chunks")]
        harness = """
const assert = require('node:assert/strict');
process.env.TZ = 'Asia/Shanghai';
class Node {
  constructor() { this.children=[]; this.events={}; this.dataset={}; this.value='';
    this.classList={add(){},toggle(){},contains:cls=>(this.className||'').split(' ').includes(cls)};
    this.nodes=new Map(); this.style={}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children=nodes; }
  setAttribute() {}
  removeAttribute() {}
  addEventListener(type, callback) { this.events[type]=callback; }
  getClientRects() { return []; }
  querySelector(selector) {
    if (!this.nodes.has(selector)) this.nodes.set(selector,new Node());
    return this.nodes.get(selector);
  }
  querySelectorAll(selector) {
    const table=this.tBodies ? this : this.nodes.get('table');
    const rows=table?.tBodies?.flatMap(body=>Array.from(body.rows)) || [];
    if (selector==='thead tr:first-child th' || selector==='th') return table?.tHead?.rows[0].cells || [];
    if (selector==='tr[data-process]') return rows.filter(row=>row.dataset.process);
    if (selector==='td[data-sort]') return rows.flatMap(row=>Array.from(row.cells||[]))
      .filter(cell=>Object.hasOwn(cell.dataset,'sort'));
    const descendants=this.children.flatMap(child=>[child,...child.querySelectorAll(selector)]);
    if (selector.startsWith('.')) return descendants.filter(child=>child.classList.contains(selector.slice(1)));
    throw new Error('Unsupported selector: '+selector);
  }
}
const nodes = new Map();
global.document = {
  documentElement:new Node(), createElement:()=>new Node(),
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id,new Node());
    return nodes.get(id);
  }
};
global.setTimeout = callback => callback();
document.getElementById('report-data').textContent = PAYLOAD;
""".replace("PAYLOAD", json.dumps(json.dumps(payload)))
        checks = """
const system = data.systems[0];
// The payload now filters dp_only processes; inject a synthetic one to exercise
// the merge-UI system-process filtering logic (hidden by default, shown via toggle).
const dpOnlyBase = data.processes[0];
const dpOnly = {...dpOnlyBase, id:'p-dp-only', name:'/system/bin/surfaceflinger',
  pids:[1361], dp_only:true, p_records:0, full_cycles:[], pid_path:[],
  pid_changes:0, concurrent:false, concurrent_cycles:0, max_concurrent_pids:1,
  required_rows:[], series:{total:0,sampled:false,points:[]}};
data.processes.push(dpOnly);
const snapshot=JSON.stringify(data);
const points = collectedIO(system,data.processes);
assert.equal(points[0].rd_kb,0);
assert.equal(points[0].wr_kb,156);
assert.equal(points[0].rchar_kb,469);
assert.equal(points[0].wchar_kb,184);
const cpu=referenceSeries(system,points,['cpu1c']);
assert.equal(cpu[0].data[0][1],42.04*8);
const otherPlatform = {...system,full_points:system.full_points.map(p=>({...p,cpu_single_core:294.28}))};
assert.equal(referenceSeries(otherPlatform,points,['cpu1c'])[0].data[0][1],42.04*7);
const unknownPlatform = {...system,full_points:system.full_points.map(p=>({...p,cpu_single_core:null}))};
assert.equal(referenceSeries(unknownPlatform,points,['cpu1c']).length,0);
assert.equal(referenceSeries(system,points,['rss_kb'])[0].data[0][1],5399);
assert.equal(referenceSeries(system,points,io).length,4);
assert.equal(JSON.stringify(data),snapshot);
setupSegment(system);
const option = role => instances.get(document.getElementById(system.id+'-'+role)).option;
for (const {option: chart} of instances.values()) {
  if (chart.xAxis.type !== 'time') continue;
  const ts = Date.UTC(2026,8,20,13,7,59);
  assert.equal(chart.xAxis.axisLabel.formatter(ts), '21:07:59');
  assert.equal(chart.dataZoom.find(z => z.type === 'slider').labelFormatter(ts), '21:07:59');
  assert.equal(chart.xAxis.axisPointer.label.formatter({value:ts}), '2026-09-20 21:07:59');
}
for (const mode of ['overlay','merge']) {
  assert.equal(option(mode+'-cpu').series[0].data[0][1],42.04*8);
  assert.equal(option(mode+'-rss').series[0].data[0][1],5399);
  assert.equal(option(mode+'-io').series.length,4);
  assert.equal(option(mode+'-io').yAxis.name,'');
  assert.equal(option(mode+'-io').yAxis.axisLabel.formatter(1536),'1.50 MB');
  assert.equal(option(mode+'-io').tooltip.valueFormatter(1048576),'1.00 GB');
}
// Reference lines and sorted tooltip dots share the same per-metric colors.
assert.deepEqual(option('overlay-io').series.map(s=>s.lineStyle.color),ioColors);
assert.equal(new Set(ioColors).size,4);
const ioTip=option('overlay-io').tooltip.formatter([{axisValue:points[0].ts}]);
for (const tipRow of ioTip.children[1].children) {
  const curve=option('overlay-io').series.find(s=>tipRow.children[1].textContent===s.name+'：');
  assert.ok(curve);assert.equal(tipRow.children[0].style.backgroundColor,curve.lineStyle.color);
}
const irqName='系统中断 · irq+softirq · 单核口径';
assert.equal(option('overlay-cpu').series[1].name,irqName);
assert.equal(option('overlay-cpu').series[1].data[0][1],system.full_points[0].cpu_irq_single_core);
// Converted single-core values take precedence; measured zero stays, missing stays absent.
const savedSystemPoints=system.full_points;
const irqCases=[3.25,null,0,1.5];
system.full_points=irqCases.map((value,i)=>({...savedSystemPoints[0],cycle:i+1,
  ts:1000*(i+1),cpu_irq:99,cpu_irq_single_core:value}));
setupSegment(system);
const irqCurves=option('overlay-cpu').series.filter(s=>s.name===irqName);
assert.deepEqual(irqCurves.flatMap(s=>s.data).map(p=>p[1]),[3.25,0,1.5]);
assert.equal(irqCurves.length,2);
assert.ok(irqCurves.every(s=>s.lineStyle.color==='#fbbf24' && s.lineStyle.type!=='dashed'));
for (const [i,value] of irqCases.entries()) {
  const box=option('overlay-cpu').tooltip.formatter([{axisValue:1000*(i+1)}]);
  const tipRow=box.children[1].children.find(r=>r.children[1].textContent===irqName+'：');
  if (value===null) assert.equal(tipRow,undefined);
  else {assert.equal(tipRow.children[0].style.backgroundColor,'#fbbf24');
    assert.equal(tipRow.children[2].textContent, (value === 0 ? '0' : value.toFixed(2)) + ' %');}
}
system.full_points=system.full_points.map(p=>({...p,cpu_irq_single_core:null}));
nodes.delete(system.id); setupSegment(system);
assert.ok(!option('overlay-cpu').series.some(s=>s.name===irqName));
system.full_points=savedSystemPoints;
nodes.delete(system.id); setupSegment(system);
assert.equal(JSON.stringify(data),snapshot);
const root=document.getElementById(system.id);
const searchWrap = new Node(), searchInput = searchWrap.querySelector('.table-search');
const searchTable = searchWrap.querySelector('table');
const searchRow = new Node();
searchRow.textContent='pid-worker PID变化4次';
searchRow.dataset.search='100, 600, 700, 800, 900';
searchTable.tBodies=[{rows:[searchRow]}];
searchTable.tHead={rows:[{cells:[]}]};
setupTable(searchWrap,()=>{});
for (const [query, hidden] of [['900',false],['100',false],['PID-WORKER',false],['999',true],['',false]]) {
  searchInput.value=query; searchInput.events.input();
  assert.equal(searchRow.hidden,hidden);
}
delete searchRow.dataset.search;
searchInput.value='pid-worker'; searchInput.events.input();
assert.equal(searchRow.hidden,false);
const precisionWrap=new Node(), precisionTable=precisionWrap.querySelector('table');
const precisionHeaders=['PID','PID变化','CPU有效周期','CPU均值 %','内存峰值'];
precisionTable.tHead={rows:[{cells:precisionHeaders.map(text=>{const cell=new Node();cell.textContent=text;return cell;})}]};
const precisionRow=new Node(); precisionRow.dataset.process=data.processes.find(p=>!p.dp_only).id;
precisionRow.cells=precisionHeaders.map((_,cellIndex)=>{const cell=new Node();cell.cellIndex=cellIndex;cell.dataset.sort='stale';return cell;});
precisionTable.tBodies=[{rows:[precisionRow]}];
normalizeTable(precisionWrap);
assert.deepEqual(precisionRow.cells.map(cell=>cell.textContent),['5589','0','1','116.30','241.33']);
assert.ok(precisionRow.dataset.search.includes('5589'));
const ioHeaders=['物理读峰值','累计读'];
precisionTable.tHead.rows[0].cells=ioHeaders.map(text=>{const cell=new Node();cell.textContent=text;return cell;});
const ioProcess=data.processes.find(p=>p.id===precisionRow.dataset.process);
const oldIO=ioProcess.metrics.rd_kb;
ioProcess.metrics.rd_kb={max:1536,total:1048576};
precisionRow.cells=ioHeaders.map((_,cellIndex)=>{const cell=new Node();cell.cellIndex=cellIndex;cell.dataset.sort='stale';return cell;});
normalizeTable(precisionWrap);
assert.deepEqual(precisionRow.cells.map(cell=>cell.textContent),['1.50 MB','1.00 GB']);
assert.deepEqual(precisionRow.cells.map(cell=>cell.dataset.sort),['1536','1048576']);
// Static statistics keep their unit annotations on the final normalization pass.
delete precisionRow.dataset.process;
normalizeTable(precisionWrap);
assert.deepEqual(precisionRow.cells.map(cell=>cell.textContent),['1.50 MB','1.00 GB']);
// Focus table sort remains MB; display uses KB to avoid rounding small increments to zero.
precisionRow.cells[0].dataset={sort:'0',ioUnit:'cycle',ioKb:'0.01'};
normalizeTable(precisionWrap);
assert.equal(precisionRow.cells[0].textContent,'0.01 KB');
assert.equal(precisionRow.cells[0].dataset.sort,'0');
const focusGroup=new Node();
precisionRow.className='measured';
precisionRow.dataset.process=ioProcess.id;
precisionRow.closest=()=>focusGroup;
precisionRow.cells=Array.from({length:7},(_,i)=>{const cell=new Node();cell.cellIndex=i+1;cell.dataset.sort='stale';return cell;});
precisionRow.querySelectorAll=()=>precisionRow.cells;
const oldWriteIO=ioProcess.metrics.wr_kb;
for (const [read,write,sorts,displays] of [
  [0.01,1536,['0','1.5'],['0.01 KB','1.50 MB']],
  [null,0,['','0'],['—','0']],
  [1048576,null,['1024',''],['1.00 GB','—']],
]) {
  ioProcess.metrics.rd_kb={max:read}; ioProcess.metrics.wr_kb={max:write};
  normalizeTable(precisionWrap);
  const cells=precisionRow.cells.slice(-2);
  assert.deepEqual(cells.map(cell=>cell.dataset.sort),sorts);
  assert.deepEqual(cells.map(cell=>cell.textContent),displays);
  assert.deepEqual(cells.map(cell=>cell.dataset.ioUnit),['cycle','cycle']);
}
ioProcess.metrics.rd_kb=oldIO;
ioProcess.metrics.wr_kb=oldWriteIO;
// Duration normalization must not erase milliseconds or alter numeric sorting.
delete precisionRow.dataset.process;
precisionRow.className='';
precisionWrap.dataset.table='cpu-peaks';
precisionTable.tHead.rows[0].cells=['上涨秒数','峰顶 CPU %'].map(text=>{const cell=new Node();cell.textContent=text;return cell;});
for (const [raw,display] of [['0.003','0.003'],['4','4'],['0','0'],['','—'],['1.23456','1.235'],['4.1','4.1']]) {
  precisionRow.cells=[raw,'4'].map((sort,cellIndex)=>{const cell=new Node();cell.cellIndex=cellIndex;cell.dataset.sort=sort;cell.textContent='—';return cell;});
  normalizeTable(precisionWrap);
  assert.equal(precisionRow.cells[0].textContent,display);
  assert.equal(precisionRow.cells[0].dataset.sort,raw);
  assert.equal(precisionRow.cells[1].textContent,'4.00');
}
const allWrap = new Node(); allWrap.dataset.table='all';
const allInput=allWrap.querySelector('.table-search'), systemToggle=allWrap.querySelector('.show-system-processes');
systemToggle.checked=false;
const allTable=allWrap.querySelector('table'), body=new Node(), header=new Node();
header.textContent='进程';
const makeRow = (id, name, system) => {
  const row=new Node(); row.dataset={process:id,systemProcess:String(system),search:'900'};
  row.textContent=name; row.cells=[{dataset:{sort:name}}]; return row;
};
const appRow=makeRow('app','app.example[worker]',false), kernelRow=makeRow('kernel','[worker]',true);
body.rows=[appRow,kernelRow]; allTable.tBodies=[body]; allTable.tHead={rows:[{cells:[header]}]};
const toggles=[];
setupTable(allWrap,id=>toggles.push(id));
const expectRows = (appHidden, kernelHidden, count) => {
  assert.equal(appRow.hidden,appHidden); assert.equal(kernelRow.hidden,kernelHidden);
  assert.equal(allWrap.querySelector('.table-count').textContent,count+' / 2 行');
};
expectRows(false,true,1);
allInput.value='[worker]'; allInput.events.input(); expectRows(false,true,1);
systemToggle.checked=true; systemToggle.events.change(); expectRows(false,false,2);
kernelRow.events.click();
header.children[0].events.click();
assert.deepEqual(body.children.map(r=>r.dataset.process),['kernel','app']);
expectRows(false,false,2);
allInput.value='app'; allInput.events.input(); expectRows(false,true,1);
allInput.value='900'; allInput.events.input(); expectRows(false,false,2);
systemToggle.checked=false; systemToggle.events.change(); expectRows(false,true,1);
allInput.value='missing'; allInput.events.input(); expectRows(true,true,0);
allInput.value=''; allInput.events.input(); expectRows(false,true,1);
let prevented=false;
appRow.events.keydown({key:'Enter',preventDefault(){prevented=true;}});
assert.equal(prevented,true); assert.deepEqual(toggles,['kernel','app']);
assert.equal(allWrap.querySelector('.scroll').scrollTop,0);
// Other tables must not acquire the all-process system filter.
searchRow.dataset.systemProcess='true'; searchInput.events.input();
assert.equal(searchRow.hidden,false);
const candidates=root.querySelector('.candidate-list');
const mergeSearch=root.querySelector('.merge-search'), mergeSystem=root.querySelector('.merge-show-system-processes');
const systemProcess=data.processes.find(p=>p.dp_only);
const systemLabel=candidates.children.find(label=>label.children[0].value===systemProcess.id);
assert.equal(systemLabel.hidden,true);
mergeSearch.value=String(systemProcess.pids[0]); mergeSearch.events.input();
assert.equal(systemLabel.hidden,true);
mergeSystem.checked=true; mergeSystem.events.change();
assert.equal(systemLabel.hidden,false);
systemLabel.children[0].checked=true; systemLabel.children[0].events.change();
mergeSystem.checked=false; mergeSystem.events.change();
assert.equal(systemLabel.hidden,true);
assert.equal(systemLabel.children[0].checked,true);
assert.equal(root.querySelector('.merge-count').textContent,1);
assert.equal(root.querySelector('.selected-list').children[0].title,processLabel(systemProcess));
mergeSearch.value='missing'; mergeSearch.events.input();
assert.ok(candidates.children.every(label=>label.hidden));
assert.ok(candidates.children.every(label=>label.hidden));
assert.equal(root.querySelector('.merge-count').textContent,1);
root.querySelector('.selected-list').children[0].children[1].events.click();
assert.equal(systemLabel.children[0].checked,false);
mergeSearch.value=''; mergeSearch.events.input();
assert.equal(candidates.scrollTop,0);
const chosen=candidates.children.find(label=>label.children[0].value===data.processes.find(p=>!p.dp_only).id).children[0];
chosen.checked=true; chosen.events.change();
root.querySelector('.merge-apply').events.click();
assert.equal(option('merge-cpu').series.length,2);
assert.equal(option('merge-cpu').series[1].data[0][1],116.30);
assert.equal(option('merge-io').series.length,8);
assert.equal(root.querySelector('.merge-add-overlay').disabled,true);
root.querySelector('.merge-add-overlay').events.click();
assert.equal(root.querySelector('.selection-tags').children.length,0);
root.querySelector('.merge-clear').events.click();
assert.equal(option('merge-cpu').series.length,1);
assert.equal(option('merge-io').series.length,4);
assert.equal(JSON.stringify(data),snapshot);
// Saved groups coexist with original processes without entering the source data or IO reference.
{
const base=data.processes.find(p=>!p.dp_only);
const clones=[1,2].map(n=>({...base,id:'merge-test-'+n,name:'app.merge.'+n,
  full_cycles:base.full_cycles.map(row=>{const copy=[...row];copy[index.rss_kb]=6;return copy;})}));
data.processes.push(...clones);
const groupSnapshot=JSON.stringify(data);
nodes.delete(system.id); setupSegment(system);
const groupRoot=document.getElementById(system.id), tags=groupRoot.querySelector('.selection-tags');
const add=groupRoot.querySelector('.merge-add-overlay'), calculate=groupRoot.querySelector('.merge-apply');
const selectMember=(id,checked=true)=>{
  const check=groupRoot.querySelector('.candidate-list').children.find(label=>label.children[0].value===id).children[0];
  check.checked=checked;check.events.change();
};
const clearGroup=()=>groupRoot.querySelector('.merge-clear').events.click();
const selectGroup=ids=>{clearGroup();ids.forEach(id=>selectMember(id));calculate.events.click();};
const all=groupRoot.querySelector('[data-table="all"]');
all.querySelector('table').tBodies=[{rows:[makeRow(base.id,base.name,false)]}];
all.querySelector('.select-top15').events.click();
assert.equal(tags.children.length,1);
const referenceBefore=JSON.stringify(option('overlay-io').series.slice(0,4));
selectGroup(clones.map(p=>p.id));
assert.equal(add.disabled,false);add.events.click();
assert.equal(tags.children.length,2);
assert.ok(tags.children[1].textContent.includes('app.merge.1 + app.merge.2'));
assert.ok(!tags.children[1].textContent.includes('PID'));
assert.equal(option('overlay-cpu').series.length,4);
assert.equal(option('overlay-cpu').series[3].data[0][1],232.6);
assert.equal(option('overlay-rss').series[2].data[0][1],0.02);
assert.equal(option('overlay-io').series.length,12);
assert.equal(JSON.stringify(option('overlay-io').series.slice(0,4)),referenceBefore);
assert.equal(option('io-physical-total').series[3].data[0][1],312);
const savedCurves=JSON.stringify(option('overlay-io').series);
add.events.click();assert.equal(tags.children.length,2);
selectGroup(clones.map(p=>p.id).reverse());add.events.click();
assert.equal(tags.children.length,2);
assert.equal(JSON.stringify(option('overlay-io').series),savedCurves);
clearGroup();assert.equal(add.disabled,true);add.events.click();
assert.equal(tags.children.length,2);
assert.equal(JSON.stringify(option('overlay-io').series),savedCurves);
selectGroup([base.id,clones[0].id,clones[1].id]);add.events.click();
assert.equal(tags.children.length,3);
assert.equal(option('overlay-cpu').series[4].data[0][1],348.9);
tags.children[1].events.click();assert.equal(tags.children.length,2);
assert.equal(option('overlay-cpu').series.length,4);
selectGroup(clones.map(p=>p.id));add.events.click();assert.equal(tags.children.length,3);
// Invalidating a pending asynchronous result must not make it addable.
let delayed;
const immediate=setTimeout;global.setTimeout=callback=>{delayed=callback;};
calculate.events.click();assert.equal(add.disabled,true);
selectMember(base.id);delayed();assert.equal(add.disabled,true);
add.events.click();assert.equal(tags.children.length,3);
global.setTimeout=immediate;
all.querySelector('.clear-selection').events.click();
assert.equal(tags.children.length,0);assert.equal(option('overlay-cpu').series.length,2);
// A DP-only member yields missing, never a fabricated zero or a partial sum.
selectGroup([base.id,systemProcess.id]);add.events.click();
assert.equal(tags.children.length,1);assert.equal(option('overlay-cpu').series.length,2);
assert.equal(JSON.stringify(data),groupSnapshot);
data.processes.splice(-clones.length);
assert.equal(JSON.stringify(data),snapshot);
}
const originalName=systemProcess.name;
for (const [name,hidden] of [['worker',true],['[worker]',true],['app.worker',false],
  ['  jkc-service ',false],['jkc',false],['jkc.example',false],['worker_jkc',true],
  ['[jkc_worker]',true],['JKC',true],['[app.worker]',true],['[app.worker',false],
  ['android.hardware.audio',true],[' android.app ',true],['.hidden.worker',true],
  ['vendor.hardware.camera',true],['vendorservice.app',true],['androidservice.app',true],
  ['com.android.app',true],[' com.android.phone ',true],['com.android',true],
  ['com.androidservice',true],['org.com.android.app',false],['jkc.com.android',false],
  ['Com.android.app',false],['com.vendor.app',false],['Android.app',false],
  ['Vendor.app',false],['jkc.vendor.service',false],
  ['/apex/com.android.runtime/bin/service',true],[' /system/bin/app.service ',true],
  ['/vendor/bin/hw/vendor.service',true],['/apex/com.androidservice',true],
  ['/apex/com.example/bin/service',false],['/system_ext/bin/app.service',false],
  ['/vendor_extra/bin/app.service',false],['/data/system/app.service',false],
  ['jkc/apex/com.android.service',false],['/System/bin/app.service',false]]) {
  systemProcess.name=name;
  nodes.delete(system.id);
  setupSegment(system);
  const wrap=document.getElementById(system.id);
  const label=wrap.querySelector('.candidate-list').children.find(label=>label.children[0].value===systemProcess.id);
  assert.equal(label.hidden,hidden,name);
  const toggle=wrap.querySelector('.merge-show-system-processes');
  toggle.checked=true; toggle.events.change();
  assert.equal(label.hidden,false,name);
  toggle.checked=false; toggle.events.change();
  assert.equal(label.hidden,hidden,name);
}
systemProcess.name=originalName;
// An omitted IO chart must not break initial rendering or merge calculation.
const getNode=document.getElementById;
document.getElementById=id=>[system.id+'-merge-io',system.id+'-overlay-io'].includes(id) ? null : getNode(id);
nodes.delete(system.id);
setupSegment(system);
const noIO=document.getElementById(system.id);
const noIOCheck=noIO.querySelector('.candidate-list').children[0].children[0];
noIOCheck.checked=true; noIOCheck.events.change();
noIO.querySelector('.merge-apply').events.click();
assert.ok(noIO.querySelector('.merge-status').textContent.startsWith('已对齐'));
const secondNoIOCheck=noIO.querySelector('.candidate-list').children[1].children[0];
secondNoIOCheck.checked=true;secondNoIOCheck.events.change();
noIO.querySelector('.merge-apply').events.click();
noIO.querySelector('.merge-add-overlay').events.click();
assert.equal(noIO.querySelector('.selection-tags').children.length,1);
document.getElementById=getNode;
assert.equal(JSON.stringify(data),snapshot);
const row = (cycle, ts, values, records=1) => {
  const r=Array(data.full_cycle_schema.length).fill(null);
  Object.entries({cycle,ts,p_records:records,...values}).forEach(([f,v])=>r[index[f]]=v);
  return r;
};
const segment={segment:0,cycle_axis:[[1,1000],[2,2000],[3,3000],[4,4000],[5,null]]};
const members=[
  {segment:0,full_cycles:[row(1,1000,{rd_kb:2,wr_kb:0}),row(2,2000,{rd_kb:null}),row(4,4000,{rd_kb:9})]},
  {segment:0,full_cycles:[row(1,1000,{rd_kb:3}),row(2,2000,{rd_kb:4}),row(5,5000,{rd_kb:100})]},
  {segment:1,full_cycles:[row(1,1000,{rd_kb:1000})]},
  {segment:0,full_cycles:[row(1,1000,{rd_kb:999},0),row(4,4500,{rd_kb:100})]}
];
const summed=collectedIO(segment,members);
assert.deepEqual(summed.map(p=>p.rd_kb),[5,4,null,9,null]);
assert.equal(summed[0].wr_kb,0);
assert.equal(summed[0].rchar_kb,null);
assert.notEqual(summed[1]._run_rd_kb,summed[3]._run_rd_kb);
assert.equal(lineSeries(summed,'rd_kb','IO','red').length,2);
assert.ok(collectedIO(segment,[]).every(p=>io.every(f=>p[f]===null)));
const longAxis=Array.from({length:1200},(_,i)=>[i+1,(i+1)*1000]);
const longSystem={segment:0,cycle_axis:longAxis};
const longProcess={segment:0,full_cycles:longAxis.map(([c,t])=>row(c,t,{rd_kb:c===501?null:1}))};
const sampled=collectedIO(longSystem,[longProcess]);
assert.equal(sampled.length,1200);
assert.equal(lineSeries(sampled,'rd_kb','IO','red').length,2);
const fullIO=collectedIO(longSystem,[longProcess],true);
assert.equal(fullIO.length,1200);
assert.equal(lineSeries(fullIO,'rd_kb','IO','red',1,0,true).flatMap(s=>s.data).length,1199);
const full=Array.from({length:725},(_,i)=>({segment:0,cycle:i+1,ts:1000*(i+1),cpu1c:i,rss_kb:1024}));
const stream=overlayStream(full,['cpu1c','rss_kb']);
const lines=lineSeries(stream.points,'cpu1c','CPU','red',1,0,true);
assert.equal(lines.flatMap(s=>s.data).length,725);
assert.deepEqual(lines[0].data[600],[601000,600,601]);
const missing=overlayStream(full.filter(p=>p.cycle!==601).map(p=>({...p})),['cpu1c']);
// Non-downsampled cycle gaps split the line; downsampled points are exempt.
assert.equal(lineSeries(missing.points,'cpu1c','CPU','red',1,0,true).length,2);
const create=document.createElement;
document.createElement=()=>{const n=new Node();n.style={};return n;};
const entries=[{stream,field:'cpu1c',name:'系统',divisor:1},
  {stream:missing,field:'cpu1c',name:'缺失进程',divisor:1}];
const tooltipRows=box=>box.children[1].children.map(row=>row.children.slice(1).map(n=>n.textContent).join(''));
const showBox=()=>overlayTooltip(entries,'%').formatter([{axisValue:601000}]);
const show=()=>tooltipRows(showBox());
const tip=overlayTooltip(entries,'%',{getBoundingClientRect:()=>({left:100,top:300,right:1000})});
assert.equal(tip.enterable,true); assert.equal(tip.hideDelay,1000);
assert.equal(tip.confine,false); assert.equal(tip.appendToBody,true);
assert.equal(tip.backgroundColor,'#172033cc');
document.documentElement.clientWidth=1000; document.documentElement.clientHeight=800;
assert.deepEqual(tip.position([500,200],[],null,null,{contentSize:[560,600]}),[-72,-112]);
assert.deepEqual(tip.position([20,10],[],null,null,{contentSize:[560,600]}),[-72,-112]); // Inside the card: remain still.
assert.deepEqual(tip.position([20,-250],[],null,null,{contentSize:[560,600]}),[32,-274]); // Outside: follow again.
assert.deepEqual(tip.position([20,10],[],null,null,{contentSize:[200,100]}),[32,-14]);
assert.deepEqual(tip.position([23,10],[],null,null,{contentSize:[200,100]}),[32,-14]); // Cross the 12px gap without chasing.
assert.deepEqual(tip.position([20,150],[],null,null,{contentSize:[200,100]}),[32,126]); // Resume following away from the card.
assert.deepEqual(show(),['系统：600.00 %']);
for (const duplicates of [2,3]) {
  entries[0].stream=overlayStream([...full,...Array.from({length:duplicates-1},()=>({...full[600]}))],['cpu1c']);
  assert.deepEqual(show(),[]); // Even a third duplicate must remain ambiguous.
}
entries[0].stream=overlayStream(full.filter(p=>p.cycle!==601),['cpu1c']);
entries[1].stream=stream;
assert.deepEqual(show(),['缺失进程：600.00 %']);
entries[0].stream=overlayStream([...full,{...full[600],cycle:9999}],['cpu1c']);
assert.deepEqual(show(),['缺失进程：600.00 %']);
assert.ok(!showBox().children[0].textContent.includes('周期'));
entries[0].stream=overlayStream([{...full[600],cycle:9999,cpu1c:700}],['cpu1c']);
assert.deepEqual(show(),['系统：700.00 %','缺失进程：600.00 %']);
assert.ok(!showBox().children[0].textContent.includes('周期'));
for (const invalid of [null,undefined,NaN,Infinity,'600']) {
  entries[0].stream=overlayStream([{...full[600],cpu1c:invalid}],['cpu1c']);
  assert.deepEqual(show(),['缺失进程：600.00 %']);
}
assert.deepEqual(tooltipRows(overlayTooltip(entries,'%').formatter([{axisValue:601001}])),[]);
const rankedEntries=[
  {stream:overlayStream([{cycle:1,ts:1000,rss_kb:2}],['rss_kb']),field:'rss_kb',name:'整机',divisor:1,reference:true},
  {stream:overlayStream([{cycle:1,ts:1000,rss_kb:1024}],['rss_kb']),field:'rss_kb',name:'小进程',divisor:1024},
  {stream:overlayStream([{cycle:1,ts:1000,rss_kb:4096}],['rss_kb']),field:'rss_kb',name:'大进程',divisor:1024},
  {stream:overlayStream([{cycle:1,ts:1000,rss_kb:null}],['rss_kb']),field:'rss_kb',name:'无效',divisor:1024},
  {stream:overlayStream([{cycle:1,ts:1000,rss_kb:0}],['rss_kb']),field:'rss_kb',name:'零进程',divisor:1024}
];
const ranked=overlayTooltip(rankedEntries,'MB').formatter([{axisValue:1000}]);
assert.deepEqual(tooltipRows(ranked),['大进程：4.00 MB','整机：2.00 MB','小进程：1.00 MB','零进程：0 MB']);
assert.deepEqual(ranked.children[1].children.map(row=>row.children[0].style.backgroundColor),
  [palette[2],'#ff6b6b',palette[1],palette[4]]);
const memory=overlayTooltip([{stream,field:'rss_kb',name:'内存',divisor:1024}],'MB');
assert.equal(tooltipRows(memory.formatter([{axisValue:601000}]))[0],'内存：1.00 MB');
assert.equal(tooltipRows(overlayTooltip([{stream,field:'cpu1c',name:'零',divisor:1}],'%')
  .formatter([{axisValue:1000}]))[0],'零：0 %');
const overviewRows = (role, ts, names) => option(role).tooltip.formatter(
  names.map(seriesName=>({axisValue:ts,seriesName})));
const originalPoints = system.full_points;
const processRows = data.processes[0].full_cycles;
const samplePoint = {...originalPoints[0],cycle:7,ts:1234,cpu_single_core:0,mem_used_mb:123,mem_avail_mb:456};
system.full_points = [samplePoint,{...samplePoint,cycle:8,ts:2234,cpu_single_core:null,mem_used_mb:null}];
data.processes[0].full_cycles = [...processRows,row(9999,1234,{cpu1c:999}),row(9999,1234,{cpu1c:999})];
setupSegment(system);
for (const [role,name,value] of [['system-cpu','CPU 总占用','0 %'],['memory','已使用内存','123.00 MB']]) {
  const box = overviewRows(role,1234,[name,'伪造进程']);
  assert.deepEqual(tooltipRows(box),[name+'：'+value]);
  assert.equal(box.children[0].textContent,'1970-01-01 08:00:01 · 周期 7');
  assert.deepEqual(tooltipRows(overviewRows(role,2234,[name])),[]);
}
assert.deepEqual(tooltipRows(overviewRows('memory',1234,['已使用内存','空闲内存'])),
  ['空闲内存：456.00 MB','已使用内存：123.00 MB']);
for (const conflictingCycle of [7,99]) {
  system.full_points = [samplePoint,{...samplePoint,cycle:conflictingCycle}];
  setupSegment(system);
  for (const [role,name] of [['system-cpu','CPU 总占用'],['memory','已使用内存']]) {
    const box = overviewRows(role,1234,[name]);
    assert.deepEqual(tooltipRows(box),[]);
    if (conflictingCycle === 7) assert.ok(box.children[0].textContent.endsWith(' · 周期 7'));
    else assert.equal(box.children[0].textContent,'1970-01-01 08:00:01');
  }
}
system.full_points = originalPoints;
data.processes[0].full_cycles = processRows;
setupSegment(system);
assert.equal(JSON.stringify(data),snapshot);
document.createElement=create;
const visibleWrap=root.querySelector('[data-table="all"]');
const selectionRows=data.processes.filter(p=>p.segment===system.segment).map(p=>{
  const row=new Node(); row.dataset.process=p.id; row.hidden=p.dp_only;
  row.classList.toggle=(name,value)=>{ if(name==='selected') row.selected=value; };
  row.setAttribute=(name,value)=>{ if(name==='aria-selected') row.ariaSelected=value; };
  return row;
});
const rootQueryAll=root.querySelectorAll.bind(root);
root.querySelectorAll=selector=>selector==='tr[data-process]' ? selectionRows : rootQueryAll(selector);
visibleWrap.querySelectorAll=()=>selectionRows;
visibleWrap.querySelector('.select-top15').events.click();
const tags=root.querySelector('.selection-tags');
const selectedCount=data.processes.filter(p=>!p.dp_only && valid(p.metrics.cpu1c.avg)).length;
assert.equal(tags.children.length,selectedCount);
visibleWrap.querySelector('.select-top15').events.click();
assert.equal(tags.children.length,selectedCount);
visibleWrap.querySelectorAll=()=>[];
visibleWrap.querySelector('.select-top15').events.click();
assert.equal(tags.children.length,selectedCount);
assert.ok(selectedCount>0);
assert.equal(selectionRows.filter(row=>row.selected).length,selectedCount);
// Clear all selections, even when every selected row is hidden by filters.
selectionRows.forEach(row=>{row.hidden=true;});
const mergeBefore=JSON.stringify(option('merge-cpu'));
const clearSelection=visibleWrap.querySelector('.clear-selection');
const assertCleared=()=>{
  assert.equal(tags.children.length,0);
  assert.ok(selectionRows.every(row=>!row.selected && row.ariaSelected==='false'));
  assert.equal(option('overlay-cpu').series.length,2);
  assert.equal(option('overlay-rss').series.length,1);
  assert.equal(option('overlay-io').series.length,4);
  assert.equal(JSON.stringify(option('merge-cpu')),mergeBefore);
};
clearSelection.events.click(); assertCleared();
clearSelection.events.click(); assertCleared();
// Re-select after clearing, then remove one process and finally clear again.
selectionRows.forEach(row=>{row.hidden=data.processes.find(p=>p.id===row.dataset.process).dp_only;});
visibleWrap.querySelectorAll=()=>selectionRows;
visibleWrap.querySelector('.select-top15').events.click();
assert.equal(tags.children.length,selectedCount);
assert.equal(selectionRows.filter(row=>row.selected).length,selectedCount);
tags.children[0].events.click();
assert.equal(tags.children.length,selectedCount-1);
assert.equal(selectionRows.filter(row=>row.selected).length,selectedCount-1);
clearSelection.events.click(); assertCleared();
assert.equal(JSON.stringify(data),snapshot);
})();
"""
        self.run_report_script(harness + prefix + checks)

    def test_report_process_pid_summary(self):
        from perf_report import render_report
        from perf_report_ui import process_row

        cases = [
            ([[900]], "900"),
            ([[900], [800], [700], [600]], "PID变化3次"),
            ([[900], [800], [700], [600], [100]], "PID变化4次"),
            ([[900], [800], [900], [800], [900]], "800, 900"),
            ([[900], [800], [700], [600], [100, 200]], "PID变化4次"),
        ]
        for sequence, expected in cases:
            with self.subTest(sequence=sequence):
                lines = []
                for cycle, pids in enumerate(sequence):
                    ts = 946684800123 + cycle * 1000
                    lines.append(SAMPLE.splitlines()[0].replace("946684800123", str(ts)))
                    # Use P records so the process carries valid data (dp_only
                    # processes are filtered from the payload).
                    base = SAMPLE.splitlines()[1]
                    for pid in pids:
                        lines.append(base.replace("946684800123", str(ts))
                                     .replace("5589", str(pid))
                                     .replace("com.desaysv.engmode", "pid-worker"))
                sid = self.import_sample("\n".join(lines) + "\n")["id"]
                html = render_report(self.store, sid)
                markup = ReportMarkup(html)
                payload = markup.payload()
                p, = payload["processes"]
                self.assertEqual(p["pid_changes"], len(sequence) - 1)
                self.assertEqual([entry["pids"] for entry in p["pid_path"]], sequence)
                self.assertEqual(process_row(p, 1)[2], expected)
                self.assertEqual(process_row(p, 1)[-1], len(sequence) - 1)
                all_table = html.split('<div class="data-table" data-table="all"', 1)[1].split('</table>', 1)[0]
                self.assertIn('>' + expected + '</td>', all_table)
                self.assertEqual(markup.processes[0]["data-search"], ', '.join(map(str, p["pids"])))

    def test_report_overview_missing_inputs_and_process_basis(self):
        from perf_report import render_report
        from perf_report_data import build_report_data
        from perf_report_ui import prepare_display
        sid = self.import_sample()["id"]
        data = prepare_display(build_report_data(self.store, sid))
        process = next(p for p in data["processes"] if not p["dp_only"])
        self.assertEqual(process["metrics"]["cpu1c"]["p95"], 116.30)
        self.assertAlmostEqual(data["systems"][0]["metrics"]["cpu_total"]["avg"], 42.04 * 8)
        for field in ("cpu_total", "cpu_user", "cpu_irq", "mem_avail_mb", "mem_total_mb"):
            with self.subTest(field=field):
                missing_sid = self.import_sample(SAMPLE.splitlines()[0] + "\n")["id"]
                with self.store.connect() as db:
                    db.execute("UPDATE records SET data=json_set(data,?,NULL) "
                               "WHERE session=? AND kind='S'", ("$." + field, missing_sid))
                    # Fixture mutation bypasses immutable imports: invalidate its prior report.
                    for t in ("report_cache", "report_data_cache"):
                        db.execute(f"DELETE FROM {t} WHERE session=?", (missing_sid,))
                html = render_report(self.store, missing_sid)
                system = ReportMarkup(html).payload()["systems"][0]
                self.assertEqual(system["metrics"][field]["count"], 0)
                derived = "cpu_idle" if field == "cpu_total" else "mem_used_mb" if field.startswith("mem") else field
                self.assertIsNone(system["metrics"][derived]["p95"])
                self.assertIsNone(system["series"]["points"][0][derived])
        empty = self.import_sample(SAMPLE.splitlines()[-1] + "\n")["id"]
        self.assertIn("整体概览", render_report(self.store, empty))

    def test_group_api_contract(self):
        from fastapi.testclient import TestClient
        from perf_api import create_app

        app = create_app(Path(self.temp.name) / "api.sqlite3")
        store = app.state.store
        sid = store.import_files([("perf.log", io.BytesIO(SAMPLE.encode()))])["id"]
        other = store.import_files([("other.log", io.BytesIO(SAMPLE.replace("42.04", "43.04").encode()))])["id"]
        base = f"/api/sessions/{sid}"
        body = {"name": "H5", "segment": 0, "members": [{"pid": 5589, "name": "com.desaysv.engmode"}]}
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            self.assertEqual(client.get(base + "/groups").status_code, 403)
            headers = {"X-Session-Token": client.get("/api/token").json()["token"]}
            client.headers.update(headers)
            self.assertEqual(client.get(base + "/groups").json(), [])
            response = client.post(base + "/groups", json=body)
            self.assertEqual(response.status_code, 201, response.text)
            gid = response.json()["id"]
            path = base + "/groups/" + gid
            self.assertEqual(client.get(path).json()["name"], "H5")
            result = client.get(path + "/analysis?kind=P&limit=64").json()
            self.assertEqual(result["statistics"]["metrics"]["cpu1c"]["p95"], 116.30)
            self.assertEqual(result["coverage"]["complete"], 1)
            self.assertEqual(client.get(path + "/analysis?kind=DP").status_code, 200)
            for query in ("kind=S", "limit=0", "limit=5001"):
                self.assertEqual(client.get(path + "/analysis?" + query).status_code, 422)
            for changes in ({"unknown": 1}, {"segment": True}, {"members": []},
                            {"start": "123"}, {"name": "a" * 121}, {"scene": "自动"},
                            {"members": [{"pid": 5589, "name": "x", "unknown": 1}]}):
                with self.subTest(changes=changes):
                    self.assertEqual(client.post(base + "/groups", json={**body, **changes}).status_code, 422)
            for changes in ({"name": " "}, {"start": 2, "end": 1},
                            {"members": body["members"] * 2},
                            {"members": [{"pid": 999, "name": "missing"}]}):
                self.assertEqual(client.post(base + "/groups", json={**body, **changes}).status_code, 400)
            self.assertEqual(client.put(path, json={**body, "name": "已更新"}).status_code, 200)
            self.assertEqual(client.get(path).json()["name"], "已更新")
            foreign = f"/api/sessions/{other}/groups/{gid}"
            for method, kwargs in (("get", {}), ("put", {"json": body}), ("delete", {})):
                self.assertEqual(getattr(client, method)(foreign, **kwargs).status_code, 404)
            settings = base + "/report-settings"
            self.assertEqual(client.get(settings).json(), {})
            resources = client.get(path + "/resources")
            self.assertEqual(resources.status_code, 200)
            self.assertEqual(set(resources.json()), {"group", "settings", "rows", "note"})
            row = resources.json()["rows"][0]
            self.assertEqual(set(row), {"member", "statistics", "kdmips"})
            self.assertEqual(set(row["statistics"]), {"cpu1c", "rss_kb", "rd_kb", "wr_kb"})
            self.assertEqual(set(row["statistics"]["cpu1c"]), {"count", "min", "avg", "max", "p95", "p99"})
            self.assertEqual(set(row["statistics"]["rd_kb"]), {"count", "min", "avg", "max", "p95", "p99", "total"})
            self.assertTrue(all(v is None for v in row["kdmips"].values()))
            self.assertEqual(row["member"]["service_category"], "未分类")
            self.assertEqual(row["member"]["related_service"], "")
            self.assertEqual(client.get(foreign + "/resources").status_code, 404)
            for invalid in ({"cpu_platform": "test", "kdmips_per_core": v}
                            for v in (True, 0, -1, "28.75")):
                self.assertEqual(client.put(settings, json=invalid).status_code, 422)
            for invalid in ({"kdmips_per_core": 1}, {"cpu_platform": " ", "kdmips_per_core": 1},
                            {"cpu_platform": "x" * 121}, {"cpu_platform":None}):
                self.assertEqual(client.put(settings, json=invalid).status_code, 422)
            for changes in ({"service_category": "invalid"}, {"related_service": "x" * 2001}):
                invalid = {**body, "members": [{**body["members"][0], **changes}]}
                self.assertEqual(client.put(path, json=invalid).status_code, 422)
            calibration = dict(cpu_platform="test", kdmips_per_core=28.75)
            self.assertEqual(client.put(settings, json=calibration).status_code, 200)
            calibrated = client.get(path + "/resources").json()
            self.assertEqual(calibrated["settings"], calibration)
            self.assertAlmostEqual(calibrated["rows"][0]["kdmips"]["avg"], 33.44)
            self.assertEqual(client.get(base + "/processes?segment=99&with_total=true").json(),
                             dict(items=[], total=0, all_total=0))
            for query in ("segment=-1", "segment=true", "segment=9223372036854775808"):
                self.assertEqual(client.get(base + "/processes?" + query).status_code, 422)
            self.assertEqual(client.put(settings, json={"hardware": "设备", "conclusion": "待评估"}).status_code, 200)
            self.assertEqual(client.get(settings).json()["hardware"], "设备")
            for invalid in ({"unknown": 1}, {"conclusion": "自动准入"}, {"tester": "x" * 201}):
                self.assertEqual(client.put(settings, json=invalid).status_code, 422)
            self.assertEqual(client.get(f"/api/sessions/{other}/report-settings").json(), {})
            self.assertEqual(client.delete(path).status_code, 200)
            self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.delete(path).status_code, 404)
            self.assertEqual(client.get("/api/sessions/missing/groups").status_code, 404)

    def test_statistics_helper_all_fields_and_percentiles(self):
        from perf_metrics import CATEGORIES, NUMERIC
        from perf_report_ui import esc, statistics
        from perf_report import timestamp

        rows = [SAMPLE.replace("42.04", str(cpu)).replace("946684800123", str(946684800123 + cpu))
                for cpu in range(1, 101)]
        sid = self.import_sample("".join(rows))["id"]
        for kind, fields in NUMERIC.items():
            result = self.store.statistics(sid, kind)
            self.assertEqual(set(result["metrics"]), set(fields))
            self.assertEqual(set(result["categories"]), set(CATEGORIES.get(kind, ())))
            self.assertEqual(result["samples"], 200 if kind == "DE" else 100)
            report = statistics(result["metrics"])
            for field in fields:
                metric = result["metrics"][field]
                self.assertEqual(metric["count"], result["samples"])
                for key in ("min", "avg", "p95", "p99", "max"):
                    self.assertIsNotNone(metric[key])
                if field != "cpu":
                    self.assertIn(esc(metric["label"]), report)
            for category in result["categories"].values():
                self.assertEqual(category["count"], result["samples"])
                self.assertEqual(sum(v["count"] for v in category["values"]), category["count"])
                self.assertAlmostEqual(sum(v["percent"] for v in category["values"]), 100)
            if kind == "S":
                self.assert_metric(result["metrics"]["cpu_total"], 100, [1, 50.5, 95, 99, 100])
                self.assertEqual(result["metrics"]["mem_avail_mb"]["avg"], 9326)
            self.assertEqual(timestamp(result["start"]), "2000-01-01T00:00:00.124+00:00")
            self.assertEqual(timestamp(result["end"]), "2000-01-01T00:00:00.223+00:00")

    def test_report_formatting_and_empty_metrics(self):
        from perf_report import render_report, timestamp
        from perf_report_ui import number, statistics

        for value, expected in ((None, "—"), (float('nan'), "—"),
                                (float('inf'), "—"), (-float('inf'), "—"),
                                (0, "0"), (0.5, "0.50"), (-2048, "-2,048.00"),
                                (12.345, "12.35"), (1234, "1,234.00"), ("文本", "文本")):
            with self.subTest(value=value):
                self.assertEqual(number(value), expected)
        self.assertEqual(timestamp(None), "—")
        self.assertEqual(timestamp(946684800123), "2000-01-01T00:00:00.123+00:00")
        self.assertEqual(timestamp(2 ** 63 - 1), str(2 ** 63 - 1) + " ms")
        sid = self.import_sample(SAMPLE.splitlines()[0] + "\n")["id"]
        report = render_report(self.store, sid)
        self.assertEqual(self.assert_report(report)["processes"], [])
        result = self.store.statistics(sid, "P")
        self.assertEqual(result["samples"], 0)
        self.assertIsNone(result["start"])
        self.assertIsNone(result["end"])
        for metric in result["metrics"].values():
            self.assert_metric(metric, 0, [None] * 5)
        empty = statistics(result["metrics"])
        self.assertIn('data-sort="0">0</td>', empty)
        self.assertIn('data-sort="">—</td>', empty)

    def test_report_statistics_escape_categories(self):
        from perf_report_ui import esc, grid, statistics

        sid = self.import_sample()["id"]
        result = self.store.statistics(sid, "P")
        payload = '<img src=x onerror="alert(1)">&\'quoted\''
        result["categories"]["pol"]["values"][0]["value"] = payload
        result["metrics"]["cpu1c"]["label"] = payload
        result["metrics"]["cpu1c"]["unit"] = payload
        report = statistics(result["metrics"])
        category = result["categories"]["pol"]["values"][0]["value"]
        report += grid([payload], [[category]], identities=[payload], role=payload)
        self.assertNotIn(payload, report)
        self.assertIn(esc(payload), report)
        markup = ReportMarkup(report)
        self.assertNotIn("img", [tag for tag, _ in markup.tags])
        self.assertTrue(all(not any(k.startswith("on") for k in attrs)
                            for _, attrs in markup.tags))
        self.assertEqual([attrs["data-process"] for _, attrs in markup.tags
                          if "data-process" in attrs], [payload])
        self.assertEqual(esc(None), "—")

    def test_report_compact_contract_and_system_resources(self):
        import re
        from unittest.mock import patch
        from perf_report_ui import esc
        from perf_report import render_report

        rows = [SAMPLE.replace("42.04", str(i)).replace("5399", str(i * 2))
                .replace("946684800123", str(946684800123 + i)) for i in range(1, 101)]
        sid = self.import_sample("".join(rows))["id"]
        with patch.object(self.store, "group_analysis", wraps=self.store.group_analysis) as groups, \
                patch.object(self.store, "report_settings", wraps=self.store.report_settings) as settings:
            report = render_report(self.store, sid)
        groups.assert_not_called()
        settings.assert_not_called()
        data = self.assert_report(report)
        self.assertEqual(len(data["processes"]), 1)  # dp_only surfaceflinger filtered out
        self.assertEqual(len(data["systems"]), 1)
        for value in data["method"].values():
            self.assertIn(esc(value), report)
        self.assertEqual(data["display_cpu_basis"], "system-and-process-single-core")
        for removed in ("1 测试环境", "6 准入结论", "附录 A", "组同周期合计统计", "请先配置准入进程组"):
            self.assertNotIn(removed, report)
        for phrase in ("选中进程 CPU %", "选中进程 内存 MB", "全进程", "离线自包含报告"):
            self.assertIn(phrase, report)
        metrics = data["systems"][0]["metrics"]
        for field, expected in (("cpu_total", [760, 792, 800]), ("mem_used_mb", [5399] * 3)):
            self.assertEqual(metrics[field]["count"], 100)
            self.assertEqual([metrics[field][key] for key in ("p95", "p99", "max")], expected)

    def test_import_naming_metadata_legacy_title_and_duplicate_are_immutable(self):
        started = 1700000000123
        result = self.store.import_files([("perf.log", io.BytesIO(SAMPLE.encode()))],
                                         "旧标题<script>ignored</script>", capture_method="SysMonitor",
                                         device_name="车机/主机", started_at=started)
        sid = result["id"]
        before = self.store.session(sid)
        expected = capture_naming("SysMonitor", "车机/主机", started)
        self.assertEqual(before["name"], expected.pop("name"))
        self.assertEqual({key: before["summary"][key] for key in expected}, expected)
        self.assertEqual(before["summary"]["first_ts"], 946684800123)
        duplicate = self.store.import_files([("renamed.log", io.BytesIO(SAMPLE.encode()))],
                                            "另一个标题", capture_method="Top",
                                            device_name="其他设备", started_at=started + 60000)
        self.assertEqual(duplicate, {"id": sid, "duplicate": True})
        self.assertEqual(self.store.session(sid), before)
        self.assertEqual(Store(self.store.path).session(sid), before)

    def test_import_duplicate_query_delete(self):
        result = self.import_sample()
        self.assertEqual(self.import_sample(), {"id": result["id"], "duplicate": True})
        overview = self.store.overview(result["id"])
        self.assertEqual(overview["summary"]["counts"]["DE"], 2)
        self.assertEqual(overview["stats"]["cpu_peak"], 42.04)
        self.assertEqual(self.store.series(result["id"], "P")["points"][0]["cpu1c"], 116.30)
        self.assertEqual(self.store.processes(result["id"])[0]["write_kb"], 156)
        self.assertTrue(self.store.delete(result["id"]))
        self.assertEqual(self.store.sessions(), [])

    def test_reboot_and_clock_rollback(self):
        text = SAMPLE + SAMPLE.replace("946684800123", "946684799123")
        text += SAMPLE.replace(",7,42.04", ",8,42.04")
        result = self.import_sample(text)
        self.assertEqual(self.store.session(result["id"])["summary"]["segments"], 3)

    def test_rollback_empty_import(self):
        with self.assertRaises(ValueError):
            self.import_sample("unknown\n")
        self.assertEqual(self.store.sessions(), [])

    def test_peak_preserving_sampling(self):
        text = "".join("S,%d,7,%d,0,0,0,0,100,200,100\n" % (i, 99 if i == 451 else 1) for i in range(1000))
        result = self.import_sample(text)
        series = self.store.series(result["id"], "S", limit=60)
        self.assertTrue(series["sampled"])
        self.assertLessEqual(len(series["points"]), 60)
        self.assertEqual(max(point["cpu_total"] for point in series["points"]), 99)

    def test_process_references_full_cycle_scope(self):
        from fastapi.testclient import TestClient
        from perf_api import create_app
        p = GroupStoreTests.p
        text = 'S,1,7,25,0,0,0,0,100,300,999\n'
        text += p(1, 1, 'selected', rd_kb=2, wr_kb=0, rchar_kb=7, wchar_kb=9)
        text += p(1, 2, 'other', rd_kb=3, wr_kb=0, rchar_kb=11, wchar_kb=13)
        text += 'S,2,7,0,0,0,0,0,100,300,999\n'
        text += p(3, 1, 'selected', rd_kb=0, wr_kb=4)
        text += 'S,0,7,100,0,0,0,0,0,300,999\n' + p(0, 9, 'other', rd_kb=999)
        sid = self.import_sample(text)['id']
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.wr_kb',NULL) WHERE session=? AND ts=1 AND pid=2", (sid,))
            db.execute("UPDATE records SET data=json_set(data,'$.mem_avail_mb',NULL) WHERE session=? AND ts=2 AND kind='S'", (sid,))
            db.execute("UPDATE records SET data=json_set(data,'$.rd_kb',NULL) WHERE session=? AND ts=3 AND kind='P'", (sid,))
        result = self.store.process_references(sid, 0)
        self.assertFalse(result['sampled'])
        self.assertEqual(result['total'], 3)
        first, absent, orphan = result['points']
        self.assertEqual(first['cpu_total'], 25)
        self.assertEqual(first['mem_used_mb'], 200)  # derive, do not trust logged used
        self.assertEqual([first[f] for f in ('rd_kb', 'wr_kb', 'rchar_kb', 'wchar_kb')], [5, 0, 18, 22])
        self.assertIsNone(absent['rd_kb'])
        self.assertIsNone(absent['mem_used_mb'])
        self.assertEqual(absent['cpu_total'], 0)
        self.assertIsNone(orphan['cpu_total'])
        self.assertIsNone(orphan['mem_used_mb'])
        self.assertIsNone(orphan['rd_kb'])
        self.assertEqual(orphan['wr_kb'], 4)
        self.assertEqual(self.store.process_references(sid, 1)['points'][0]['rd_kb'], 999)
        self.assertEqual(self.store.process_references(sid, 99)['points'], [])
        with TestClient(create_app(self.store.path), base_url='http://127.0.0.1:8765') as client:
            client.headers['X-Session-Token'] = client.get('/api/token').json()['token']
            path = f'/api/sessions/{sid}/process-references'
            response = client.get(path, params={'segment': 0})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), result)
            self.assertEqual(client.get(path).status_code, 422)
            self.assertEqual(client.get(path, params={'segment': -1}).status_code, 422)

    def test_process_references_aggregate_before_sampling(self):
        p = GroupStoreTests.p
        text = ''.join(GroupStoreTests.s(i) + p(i, 1, 'a', rd_kb=70 if i == 451 else 1)
                       + p(i, 2, 'b', rd_kb=80 if i == 451 else 2) for i in range(1000))
        sid = self.import_sample(text)['id']
        result = self.store.process_references(sid, 0, limit=64)
        self.assertTrue(result['sampled'])
        self.assertEqual(result['total'], 1000)
        self.assertLessEqual(len(result['points']), 64)
        self.assertEqual(max(point['rd_kb'] for point in result['points']), 150)

    def test_small_series_is_not_sampled(self):
        result = self.import_sample("".join("S,%d,7,1,0,0,0,0,100,200,100\n" % i for i in range(100)))
        series = self.store.series(result["id"], "S", limit=100)
        self.assertFalse(series["sampled"])
        self.assertEqual(len(series["points"]), 100)

    def test_large_io_sum_does_not_overflow(self):
        from perf_parser import SCHEMAS
        row = SAMPLE.splitlines()[1].split(",")
        for field in ("rd_kb", "wr_kb"):
            row[SCHEMAS["P"].split().index(field) + 1] = str(2**63 - 1)
        result = self.import_sample((",".join(row) + "\n") * 3)
        process = self.store.processes(result["id"])[0]
        for field in ("read_kb", "write_kb"):
            self.assertEqual(process[field], float(3 * (2**63 - 1)))

    def test_all_fields_statistics_and_cache(self):
        from perf_parser import SCHEMAS
        from perf_metrics import NUMERIC, CATEGORIES, IDENTIFIERS, INCREMENTS
        sid = self.import_sample()["id"]
        for kind, schema in SCHEMAS.items():
            result = self.store.statistics(sid, kind, segment=0)
            self.assertEqual(set(result["metrics"]), set(schema.split()) - IDENTIFIERS)
            self.assertEqual(set(result["categories"]), set(CATEGORIES.get(kind, ())))
            for field in NUMERIC[kind]:
                metric = result["metrics"][field]
                self.assertGreater(metric["count"], 0)
                self.assertIsNotNone(metric["p95"])
                self.assertIsNotNone(metric["p99"])
                self.assertEqual("total" in metric, field in INCREMENTS)
            self.assertEqual(result, self.store.statistics(sid, kind, segment=0))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0], 5)
        self.assertTrue(self.store.delete(sid))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0], 0)
        with self.assertRaises(KeyError):
            self.store.statistics(sid, "S")

    def test_exact_percentiles_independent_of_sampling(self):
        text = "".join(f"S,{i},7,{i},0,0,0,0,100,200,100\n" for i in range(1, 101))
        sid = self.import_sample(text)["id"]
        self.store.series(sid, "S", limit=64)
        metric = self.store.statistics(sid, "S")["metrics"]["cpu_total"]
        self.assertEqual([metric[k] for k in ("count", "min", "max", "avg", "p95", "p99")],
                         [100, 1, 100, 50.5, 95, 99])
        empty = self.store.statistics(sid, "DP")["metrics"]["size_kb"]
        self.assertEqual(empty["count"], 0)
        self.assertIsNone(empty["p99"])
        single = self.import_sample("D,1,2,3\n")["id"]
        self.assertEqual(self.store.statistics(single, "D")["metrics"]["total_mb"]["p95"], 2)

    def test_statistics_identity_categories_and_sort(self):
        from perf_parser import SCHEMAS
        fields = SCHEMAS["P"].split()
        template = SAMPLE.splitlines()[1].split(",")
        def row(ts, name, cpu, delta, policy, core):
            values = template.copy()
            for field, value in dict(ts=ts, name=name, cpu=cpu, cpu1c=cpu + 200, rss_delta_kb=delta,
                                     pol=policy, cpu_core=core, rd_kb=2**63-1).items():
                values[fields.index(field) + 1] = str(value)
            return ",".join(values) + "\n"
        text = row(1, "a", 1, -10, "?", -1) + row(2, "a", 2, 5, "CFS", 2)
        text += row(3, "b", 99, 0, "FF", 0) + row(0, "a", 100, 0, "RR", 1)
        sid = self.import_sample(text)["id"]
        stats = self.store.statistics(sid, "P", pid=5589, segment=0, name="a")
        self.assertEqual(stats["samples"], 2)
        self.assertEqual(stats["metrics"]["cpu"]["p99"], 2)
        self.assertEqual(stats["metrics"]["rss_delta_kb"]["total"], -5)
        self.assertGreater(stats["metrics"]["cpu1c"]["p95"], 100)
        self.assertEqual(stats["metrics"]["rd_kb"]["total"], float(2*(2**63-1)))
        self.assertEqual(stats["categories"]["cpu_core"]["values"][0]["value"], -1)
        self.assertEqual(stats["categories"]["pol"]["values"][0]["percent"], 50)
        self.assertEqual(self.store.statistics(sid, "P", pid=1)["samples"], 0)
        for sort in ("cpu_p95", "cpu_p99"):
            rows = self.store.processes(sid, sort=sort)
            self.assertEqual([r[sort] for r in rows], [300, 299, 202])
            self.assertEqual(self.store.processes(sid, sort=sort, limit=1, offset=1)[0]["name"], "b")

    def test_process_search_pagination_and_persistent_cache(self):
        import sqlite3
        from contextlib import contextmanager
        from unittest.mock import patch
        text = "".join(SAMPLE.splitlines()[1].replace("5589", str(1000 + i)).replace(
            "com.desaysv.engmode", f"App.worker{i:03}") + "\n" for i in range(125))
        text += "DP,946684800123,9000,512,1,special%_name\n"
        sid = self.import_sample(text)["id"]
        result = self.store.processes(sid, with_total=True)
        self.assertEqual((result["total"], result["all_total"]), (126, 126))
        rows = [row for offset in range(0, 126, 20)
                for row in self.store.processes(sid, limit=20, offset=offset)]
        self.assertEqual(len({(r["segment"], r["pid"], r["name"]) for r in rows}), 126)
        self.assertEqual(rows[-1]["samples"], 0)
        self.assertIsNone(rows[-1]["cpu_p95"])
        self.assertEqual(self.store.processes(sid, q=" APP.WORKER124 ")[0]["pid"], 1124)
        self.assertEqual(self.store.processes(sid, q="1124")[0]["name"], "App.worker124")
        self.assertEqual(self.store.processes(sid, q="%_")[0]["pid"], 9000)
        empty = self.store.processes(sid, q="' OR 1=1 --", with_total=True)
        self.assertEqual((empty["items"], empty["total"], empty["all_total"]), ([], 0, 126))
        beyond = self.store.processes(sid, offset=999, q="worker", with_total=True)
        self.assertEqual((beyond["items"], beyond["total"]), ([], 125))
        reopened = Store(self.store.path)
        connect = reopened.connect
        @contextmanager
        def cached_only():
            with connect() as db:
                db.set_authorizer(lambda action, table, *args: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_READ and table == "records"
                                  else sqlite3.SQLITE_OK)
                yield db
        with patch.object(reopened, "connect", cached_only):
            for sort in ("cpu_peak", "cpu_avg", "cpu_p95", "cpu_p99", "rss_peak_kb",
                         "read_kb", "write_kb", "wait_peak", "dmabuf_peak_kb"):
                self.assertTrue(reopened.processes(sid, sort=sort, q="worker", offset=100))
        other = self.import_sample()["id"]
        self.assertEqual(self.store.processes(other, with_total=True)["total"], 2)
        self.store.delete(sid)
        with self.store.connect() as db:
            for table in ("process_rank_v3", "process_rank_ready_v3"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE session=?", (sid,)).fetchone()[0], 0)
        with self.assertRaises(KeyError):
            reopened.processes(sid)

    def test_merged_process_identity_statistics_and_pid_changes(self):
        p = GroupStoreTests.p
        for changes in range(5):
            sequence = [111, 222, 333, 444, 555][:changes + 1]
            text = ''.join(p(i + 1, pid, 'same', cpu=i + 1) +
                           f'DP,{i + 1},{pid},100,1,same\n' for i, pid in enumerate(sequence))
            sid = self.import_sample(text)['id']
            row = self.store.processes(sid, merge_names=True)[0]
            self.assertEqual(row['pid_changes'], changes)
            self.assertEqual(row['pid_path'], [[pid] for pid in sequence[:4]])
            self.assertEqual(row['pids'], sequence)
            self.assertFalse(row['concurrent_pids'])
        text = p(1, 111, 'same', cpu=1, cpu1c=8) + p(2, 111, 'same', cpu=2, cpu1c=16)
        text += p(3, 222, 'same', cpu=99, cpu1c=792) + p(4, 111, 'same', cpu=3, cpu1c=24)
        text += p(0, 333, 'same', cpu=100, cpu1c=800)  # rollback creates a separate segment
        text += 'DP,0,888,100,1,dma-only\n'
        sid = self.import_sample(text)['id']
        result = self.store.processes(sid, merge_names=True, with_total=True)
        self.assertEqual(result['total'], 3)
        row = next(r for r in result['items'] if r['segment'] == 0)
        self.assertEqual(row['pid_path'], [[111], [222], [111]])
        self.assertEqual(row['pid_changes'], 2)
        self.assertEqual(row['samples'], 4)
        self.assertEqual(row['cpu_avg'], 210)
        self.assertEqual(row['cpu_p95'], 792)
        self.assertEqual(row['cpu_p99'], 792)
        stats = self.store.statistics(sid, 'P', segment=0, name='same')
        self.assertEqual(stats['metrics']['cpu1c']['avg'], row['cpu_avg'])
        self.assertEqual(stats['metrics']['rd_kb']['total'], row['read_kb'])
        series = self.store.series(sid, 'P', segment=0, name='same')
        self.assertEqual([r['pid'] for r in series['points']], [111, 111, 222, 111])
        self.assertEqual(len(self.store.processes(sid)), 4)  # legacy identity unchanged
        self.assertEqual(self.store.processes(sid, q='222', merge_names=True), [row])
        dma = self.store.processes(sid, q='dma-only', merge_names=True)[0]
        self.assertEqual(dma['samples'], 0)
        self.assertIsNone(dma['cpu_p95'])
        self.assertEqual(dma['pid_path'], [[888]])

    def test_merged_process_cycles_cache_and_api(self):
        import sqlite3
        from contextlib import contextmanager
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from perf_api import create_app
        p = GroupStoreTests.p
        text = (p(1, 111, 'same') + p(1, 222, 'same') + p(1, 111, 'same') +
                'DP,1,111,100,1,same\n' + p(2, 222, 'same') + p(2, 111, 'same') +
                p(3, 333, 'same') + p(3, 444, 'other%_'))
        sid = self.import_sample(text)['id']
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.store.processes(sid, merge_names=True), range(8)))
        self.assertTrue(all(r == results[0] for r in results))
        row = next(r for r in results[0] if r['name'] == 'same')
        self.assertEqual(row['pid_path'], [[111, 222], [333]])
        self.assertEqual(row['pid_changes'], 1)
        self.assertTrue(row['concurrent_pids'])
        reopened = Store(self.store.path)
        connect = reopened.connect
        @contextmanager
        def cached_only():
            with connect() as db:
                db.set_authorizer(lambda action, table, *args: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_READ and table == 'records'
                                  else sqlite3.SQLITE_OK)
                yield db
        with patch.object(reopened, 'connect', cached_only):
            for sort in ('cpu_peak', 'cpu_avg', 'cpu_p95', 'cpu_p99', 'rss_peak_kb',
                         'read_kb', 'write_kb', 'wait_peak', 'dmabuf_peak_kb'):
                self.assertEqual(reopened.processes(sid, sort=sort, q='222', merge_names=True), [row])
            self.assertEqual(len(reopened.processes(sid, q='%_', merge_names=True)), 1)
            self.assertEqual(reopened.processes(sid, q=',', merge_names=True), [])
            pages = [reopened.processes(sid, limit=1, offset=i, merge_names=True)[0] for i in range(2)]
            self.assertEqual(len({r['name'] for r in pages}), 2)
        with TestClient(create_app(self.store.path), base_url='http://127.0.0.1:8765') as client:
            client.headers['X-Session-Token'] = client.get('/api/token').json()['token']
            response = client.get(f'/api/sessions/{sid}/processes?merge_names=true&with_total=true&q=222')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'items': [row], 'total': 1, 'all_total': 2})
        empty = self.import_sample('D,1,2,3\n')['id']
        self.assertEqual(self.store.processes(empty, merge_names=True, with_total=True),
                         {'items': [], 'total': 0, 'all_total': 0})
        self.store.delete(sid)
        with self.store.connect() as db:
            for table in ('process_name_rank_v2', 'process_name_ready_v2'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table} WHERE session=?', (sid,)).fetchone()[0], 0)

    def test_rss_raw_distribution_segment_and_legacy_cache(self):
        import sqlite3
        from contextlib import contextmanager
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from perf_api import create_app
        p = GroupStoreTests.p
        text = ''.join(p(i, 1, 'same', rss_kb=i) for i in range(1, 101))
        text += p(100, 2, 'same', rss_kb=1000) + p(101, 2, 'same', rss_kb=2000)
        text += p(102, 2, 'same', rss_kb=9999) + 'DP,102,3,10,1,dma\n'
        text += p(1, 4, 'same', rss_kb=3000)
        sid = self.import_sample(text)['id']
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.rss_kb',NULL) WHERE session=? AND ts=102 AND kind='P'", (sid,))
        single = self.store.processes(sid, segment=0, q='1')[0]
        self.assertEqual([single[k] for k in ('rss_avg_kb', 'rss_p95_kb', 'rss_p99_kb')], [50.5, 95, 99])
        merged = self.store.processes(sid, segment=0, merge_names=True, q='same')[0]
        self.assertAlmostEqual(merged['rss_avg_kb'], 78.92)
        self.assertEqual((merged['rss_p95_kb'], merged['rss_p99_kb']), (97, 1000))
        self.assertEqual(merged['samples'], 103)
        dma = self.store.processes(sid, q='dma')[0]
        self.assertTrue(all(dma[k] is None for k in ('rss_avg_kb', 'rss_p95_kb', 'rss_p99_kb')))
        for invalid in (True, -1, '0', 2**63):
            with self.assertRaises(ValueError):
                self.store.processes(sid, segment=invalid)
        # Simulate a database whose original rank caches are already populated.
        with self.store.connect() as db:
            db.execute('DROP TABLE process_rss_rank_v1')
            db.execute('DROP TABLE process_rss_ready_v1')
        reopened = Store(self.store.path)
        self.assertEqual(reopened.processes(sid, segment=0, merge_names=True, q='same'), [merged])
        connect = reopened.connect
        @contextmanager
        def cached_only():
            with connect() as db:
                db.set_authorizer(lambda action, table, *args: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_READ and table == 'records'
                                  else sqlite3.SQLITE_OK)
                yield db
        with patch.object(reopened, 'connect', cached_only):
            for sort in ('rss_avg_kb', 'rss_p95_kb', 'rss_p99_kb'):
                self.assertEqual([r['pid'] for r in reopened.processes(sid, sort=sort, segment=0)], [2, 1, 3])
                result = reopened.processes(sid, sort=sort, segment=0, merge_names=True, q='same', with_total=True)
                self.assertEqual(result, dict(items=[merged], total=1, all_total=2))
                self.assertEqual(reopened.processes(sid, segment=1)[0]['rss_avg_kb'], 3000)
        with TestClient(create_app(self.store.path), base_url='http://127.0.0.1:8765') as client:
            client.headers['X-Session-Token'] = client.get('/api/token').json()['token']
            for sort in ('rss_avg_kb', 'rss_p95_kb', 'rss_p99_kb'):
                response = client.get(f'/api/sessions/{sid}/processes', params=dict(
                    sort=sort, segment=0, merge_names='true', with_total='true', q='same'))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), dict(items=[merged], total=1, all_total=2))
        self.store.delete(sid)
        with self.store.connect() as db:
            for table in ('process_rss_rank_v1', 'process_rss_ready_v1'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table} WHERE session=?', (sid,)).fetchone()[0], 0)

    def test_process_cpu1c_ranking_and_legacy_cache(self):
        from fastapi.testclient import TestClient
        from perf_api import create_app
        p = GroupStoreTests.p
        text = ''.join(p(i, 1, 'same', cpu=1, cpu1c=i * 8) for i in range(1, 101))
        text += p(101, 2, 'same', cpu=1, cpu1c=1600)
        text += p(102, 3, 'rival', cpu=99, cpu1c=1)
        text += p(103, 4, 'zero', cpu=99, cpu1c=0)
        text += p(104, 5, 'missing', cpu=99) + 'DP,104,6,10,1,dma\n'
        text += p(1, 7, 'same', cpu=99, cpu1c=2)
        sid = self.import_sample(text)['id']
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_remove(data,'$.cpu1c') WHERE session=? AND pid=5", (sid,))
        single = self.store.processes(sid, q='1', segment=0)[0]
        self.assertEqual([single[k] for k in ('cpu_peak', 'cpu_avg', 'cpu_p95', 'cpu_p99')],
                         [800, 404, 760, 792])
        merged = self.store.processes(sid, merge_names=True, q='same', segment=0)[0]
        self.assertEqual((merged['cpu_peak'], merged['cpu_p95'], merged['cpu_p99']), (1600, 768, 800))
        self.assertAlmostEqual(merged['cpu_avg'], 415.84)
        self.assertEqual(merged['samples'], 101)
        for merge in (False, True):
            for sort in ('cpu_peak', 'cpu_avg', 'cpu_p95', 'cpu_p99'):
                rows = self.store.processes(sid, merge_names=merge, sort=sort, segment=0)
                self.assertEqual(rows[0]['name'], 'same')  # cpu would incorrectly put rival first
                self.assertEqual([r['name'] for r in rows[-4:]],
                                 ['rival', 'zero'] + (['dma', 'missing'] if merge else ['missing', 'dma']))
                self.assertEqual(rows[-3][sort], 0)
                self.assertIsNone(rows[-2][sort])  # no fallback to cpu
                self.assertIsNone(rows[-1][sort])
                page = self.store.processes(sid, merge_names=merge, sort=sort, segment=0, limit=1, offset=1)
                self.assertEqual(page, rows[1:2])
        self.assertEqual(self.store.processes(sid, merge_names=True, segment=1)[0]['cpu_peak'], 2)
        # Simulate populated pre-upgrade caches, with stale cpu-based results.
        versions = (('process_rank_v3', 'process_rank_v2'),
                    ('process_rank_ready_v3', 'process_rank_ready_v2'),
                    ('process_name_rank_v2', 'process_name_rank_v1'),
                    ('process_name_ready_v2', 'process_name_ready_v1'))
        with self.store.connect() as db:
            for current, old in versions:
                db.execute(f'ALTER TABLE {current} RENAME TO {old}')
            for old in ('process_rank_v2', 'process_name_rank_v1'):
                db.execute(f'UPDATE {old} SET cpu_peak=-999,cpu_avg=-999,cpu_p95=-999,cpu_p99=-999')
        reopened = Store(self.store.path)
        self.assertEqual(reopened.processes(sid, q='1', segment=0), [single])
        self.assertEqual(reopened.processes(sid, merge_names=True, q='same', segment=0), [merged])
        with TestClient(create_app(self.store.path), base_url='http://127.0.0.1:8765') as client:
            client.headers['X-Session-Token'] = client.get('/api/token').json()['token']
            for sort in ('cpu_peak', 'cpu_avg', 'cpu_p95', 'cpu_p99'):
                response = client.get(f'/api/sessions/{sid}/processes', params=dict(
                    sort=sort, segment=0, merge_names='true', limit=1))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [merged])

    def test_process_cache_concurrent_and_empty(self):
        from concurrent.futures import ThreadPoolExecutor
        sid = self.import_sample()["id"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.store.processes(sid), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM process_rank_v3").fetchone()[0], 2)
        empty = self.import_sample("D,1,2,3\n")["id"]
        for _ in range(2):
            self.assertEqual(self.store.processes(empty, with_total=True),
                             {"items": [], "total": 0, "all_total": 0})

    def test_rotation_split_cycle_and_duplicate_file(self):
        lines = SAMPLE.splitlines(keepends=True)
        result = self.store.import_files([
            ("perf.log", io.BytesIO("".join(lines[1:]).encode())),
            ("perf.1.log", io.BytesIO(lines[0].encode())),
            ("copy.log", io.BytesIO(lines[0].encode())),
        ])
        summary = self.store.session(result["id"])["summary"]
        self.assertEqual(summary["cycles"], 1)
        self.assertEqual(summary["orphan_cycles"], 0)
        self.assertEqual(summary["duplicate_files"], 1)


class GroupStoreTests(ReportAssertions, unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "groups.sqlite3")

    @staticmethod
    def p(ts, pid=1, name="a", **changes):
        from perf_parser import SCHEMAS
        fields = SCHEMAS["P"].split()
        values = SAMPLE.splitlines()[1].split(",")
        for field, value in dict(ts=ts, pid=pid, name=name, **changes).items():
            values[fields.index(field) + 1] = str(value)
        return ",".join(values) + "\n"

    @staticmethod
    def s(ts):
        return f"S,{ts},7,1,0,0,0,0,100,200,100\n"

    def load(self, text):
        return self.store.import_files([("perf.log", io.BytesIO(text.encode()))])["id"]

    @staticmethod
    def config(**changes):
        return dict(dict(name="组合", segment=0, members=[dict(pid=1, name="a"),
                        dict(pid=2, name="b")]), **changes)

    def test_exceedance_processes_exact_sample_and_validity(self):
        import sqlite3
        from perf_report_data import _exceedance_processes

        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TEMP TABLE report_source (id INTEGER PRIMARY KEY, '
                       'segment, cycle, ts, kind, pid, name, source, line, data)')
            def add(pid, name, cpu, *, segment=0, cycle=1, ts=1001, kind='P'):
                db.execute('INSERT INTO report_source VALUES (NULL,?,?,?,?,?,?,?,?,?)',
                           (segment, cycle, ts, kind, pid, name, 'fixture', 1,
                            json.dumps(dict(cpu1c=cpu, cpu=999))))
            add(1, 'same', 200)
            add(2, 'same', 190)  # Same name, distinct PID: not summed.
            add(3, '/system/bin/test', 180)
            add(4, 'tie-a', 100)
            add(5, 'tie-b', 100)
            add(6, 'zero', 0)
            add(7, 'missing', None)
            add(8, 'invalid', 'bad')
            add(9, 'nonfinite', float('inf'))
            add(10, 'duplicate', 999)
            add(10, 'duplicate', 888)
            add(11, 'wrong-time', 999, ts=1002)
            add(12, 'dp-only', 999, kind='DP')
            add(None, 'missing-pid', 999)
            add(13, 'missing-time', 999, ts=None)
            add(14, 'other-cycle', 777, cycle=2, ts=1002)
            add(15, 'other-segment', 666, segment=1)
            result = _exceedance_processes(db, 0, 1, 1001)
            self.assertEqual(result['valid_processes'], 6)
            self.assertEqual([p['pid'] for p in result['processes']], [1, 2, 3, 4, 5, 6])
            self.assertEqual(result['processes'][-1]['cpu1c'], 0)
            self.assertEqual([p['pid'] for p in result['top_processes']], [1, 2, 3, 4, 5])
            self.assertTrue(all(p['name'] and p['cpu1c'] is not None
                                for p in result['top_processes']))
            self.assertEqual(_exceedance_processes(db, 0, 2, 1002)['top_processes'][0]['pid'], 14)
            self.assertEqual(_exceedance_processes(db, 1, 1, 1001)['top_processes'][0]['pid'], 15)
            self.assertEqual(_exceedance_processes(db, 0, 1, None)['top_processes'], [])
            add(6, 'zero', 0, cycle=3)
            lone = _exceedance_processes(db, 0, 3, 1001)
            self.assertEqual(lone['valid_processes'], 1)
            self.assertEqual(lone['top_processes'][0]['cpu1c'], 0)
            self.assertEqual(_exceedance_processes(db, 0, 4, 1001)['top_processes'], [])

    def test_exceedance_top_processes_report_and_thresholds(self):
        from perf_report_data import build_report_data
        from perf_report_ui import render_document, stamp
        from perf_report import timestamp

        start = 946684800123
        hostile = '<img src=x onerror=alert(1)>'
        rows = []
        for i, cpu in enumerate([85, 85.01, 99, 100] + [91] * 201):
            ts = start + i  # Different cycles within the same second.
            rows.append(f'S,{ts},7,{cpu},0,0,0,0,100,200,100\n')
            if i == 1:
                rows.append(self.p(ts, pid=20, name=hostile, cpu1c=321))
                rows.append(self.p(ts, pid=21, name='zero', cpu1c=0))
            elif i == 2:
                rows.append(self.p(ts, pid=22, name='next-cycle', cpu1c=222))
            elif i == 204:
                for pid in range(1, 9):
                    rows.append(self.p(ts, pid=pid, name='last', cpu1c=pid * 10))
        sid = self.load(''.join(rows))
        source = build_report_data(self.store, sid, include_full_system=True)
        exceed = source['systems'][0]['cpu_exceedances']
        self.assertEqual(exceed['valid_samples'], 205)
        self.assertEqual([t['count'] for t in exceed['thresholds']], [204, 2, 1])
        self.assertEqual(exceed['total'], 204)
        self.assertTrue(exceed['truncated'])
        self.assertEqual(len(exceed['details']), 200)
        self.assertEqual([t['threshold'] for t in exceed['thresholds']], [85, 95, 99])
        self.assertEqual(len(exceed['timeline']), 205)
        self.assertNotIn('processes', exceed['timeline'][0])  # Exactly 85% is not over.
        self.assertEqual(exceed['timeline'][1]['cpu_total'], 85.01)
        self.assertEqual(exceed['timeline'][1]['cpu_single_core'], 680.08)
        self.assertEqual([p['pid'] for p in exceed['timeline'][-1]['processes']], list(range(8, 0, -1)))
        self.assertEqual(len({p['record_id'] for p in exceed['timeline']}), 205)
        first, second, empty = exceed['details'][:3]
        self.assertEqual([p['pid'] for p in first['top_processes']], [20, 21])
        self.assertEqual([p['pid'] for p in second['top_processes']], [22])
        self.assertEqual(empty['top_processes'], [])
        html = render_document(source)
        table = html.split('<div class="data-table" data-table="cpu-exceedances">', 1)[1].split('</table>', 1)[0]
        self.assertIn('当时全进程 CPU 前5名 · 单核 %', table)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;', table)
        self.assertNotIn(hostile, table)
        self.assertIn('321.00%\n2. zero（PID 21）：0%', table)
        self.assertIn('无有效进程样本', table)
        self.assertNotIn('.124', table)
        self.assertEqual(stamp(start, seconds=True),
                         datetime.fromisoformat(timestamp(start, local=True)).isoformat(timespec='seconds'))
        self.assertIn('.123', stamp(start))  # Public precision remains intact.

    def test_cpu_peaks_report_and_process_deltas(self):
        from perf_report_data import build_report_data
        from perf_report_ui import render_document, prepare_display
        rows = []
        for i, (total, user, kernel) in enumerate([(10, 6, 3), (30, 12, 16), (30, 12, 16), (49.99, 20, 25)]):
            ts = 1000 + i
            rows.append(f'S,{ts},7,{total},{user},{kernel},0,1,100,200,100\n')
            rows.append(self.p(ts, pid=1, name='same', cpu1c=i * 80))
            rows.append(self.p(ts, pid=2, name='zero', cpu1c=0))
            if i:
                rows.append(self.p(ts, pid=10 + i, name='<hostile>', cpu1c=10))
        data = build_report_data(self.store, self.load(''.join(rows)), include_full_system=True)
        system = data['systems'][0]
        peaks = system['cpu_peaks']
        self.assertEqual(peaks['rise_count'], 1)
        self.assertEqual(peaks['maximum'], 49.99)
        self.assertEqual([e['index'] for e in peaks['events']], [3])
        rise = peaks['events'][0]
        self.assertEqual(rise['valley_index'], 0)
        self.assertEqual(rise['previous_index'], 0)
        self.assertEqual(rise['delta_total'], 39.99)
        self.assertEqual(rise['delta_cpu1c'], 319.92)
        self.assertEqual(rise['previous_cpu1c'], 80)
        self.assertEqual(rise['delta_user'], 112)
        self.assertEqual(rise['delta_sys'], 176)
        self.assertEqual(rise['duration_seconds'], 0.003)
        self.assertEqual(rise['previous_sample_delta_total'], 19.99)
        self.assertFalse(rise['confirmed'])
        self.assertEqual([(p['name'], p['delta_cpu1c']) for p in rise['processes']],
                         [('same', 240), ('zero', 0), ('<hostile>', None),
                          ('<hostile>', None), ('<hostile>', None)])
        self.assertEqual(system['cpu_exceedances']['total'], 0)
        self.assertEqual(prepare_display(data)['systems'][0]['cpu_peaks'], peaks)
        html = render_document(data)
        self.assertIn('峰值分析 · 谷底到峰顶', html)
        table = html.split('<div class="data-table" data-table="cpu-peaks">', 1)[1].split('</table>', 1)[0]
        self.assertIn('&lt;hostile&gt;', table)
        self.assertNotIn('<hostile>', table)
        self.assertIn('<details class="panel"><summary>峰值分析 · 谷底到峰顶与峰顶到谷底</summary>', html)
        self.assertEqual(table.count('<th scope="col">'), 9)
        self.assertIn('<td data-sort="0.003">0.003</td>', table)
        self.assertIn('上涨秒数', table)
        self.assertIn('未确认', table)

    def test_cpu_peaks_continuity_boundaries(self):
        import sqlite3
        from perf_report_data import _build_cpu_peaks
        def point(cycle, cpu, ts=1000, capacity=800):
            return dict(record_id=cycle, cycle=cycle, ts=ts, cpu_total=cpu,
                        cpu_capacity=capacity, cpu_user_single_core=None,
                        cpu_sys_single_core=0, processes=[])
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TEMP TABLE report_source (id, segment, cycle, ts, kind, pid, name, source, line, data)')
            def peaks(points):
                for i, p in enumerate(points):
                    p['record_id'] = i + 1
                return _build_cpu_peaks(db, 0, points)
            self.assertEqual(peaks([])['events'], [])
            self.assertEqual(peaks([point(1, None)])['events'], [])
            for points in (
                [point(1, 10), point(3, 50)],
                [point(1, 10), point(2, None), point(3, 50)],
                [point(1, 10), point(2, 50, ts=999)],
                [point(1, 10), point(2, 50, ts=None)],
                [point(1, 10), point(2, 50, capacity=400)],
                [point(1, 10), point(1, 10), point(2, 50)],
                [point(1, 10), point(2, 50), point(2, 50)],
                [point(1, 10, capacity=None), point(2, 50, capacity=None)],
                [point(1, 10, capacity=0), point(2, 50, capacity=0)],
                [point(1, 10, capacity=float('inf')), point(2, 50, capacity=float('inf'))],
                [point(1,float('nan')), point(2, 50)],
                [point(1, float('inf')), point(2, 50)],
            ):
                result = peaks(points)
                self.assertEqual(result['rise_count'], 0)
                self.assertIsNone(result['events'][0]['previous_index'])
                self.assertIsNone(result['events'][0]['delta_sys'])
                self.assertIsNone(result['events'][0]['valley_index'])
                self.assertIsNone(result['events'][0]['duration_seconds'])
                self.assertFalse(result['events'][0]['confirmed'])
                self.assertTrue(all(not p['peak_comparable'] for p in points))
            result = peaks([point(1, 0), point(2, 20), point(3, 20)])
            self.assertEqual(result['rise_count'], 1)
            self.assertTrue(result['events'][0]['is_maximum'])
            self.assertIsNone(result['events'][0]['delta_user'])
            self.assertEqual(result['events'][0]['delta_sys'], 0)
            result = peaks([point(i, 0 if i % 2 else 30) for i in range(1, 405)])
            self.assertEqual(result['rise_count'], 202)
            self.assertEqual(len(result['events']), 202)

    def test_cpu_peaks_hysteresis_and_parameters(self):
        import sqlite3
        from perf_report_data import _build_cpu_peaks
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TEMP TABLE report_source (id, segment, cycle, ts, kind, pid, name, source, line, data)')
            def run(values, **options):
                points = [dict(record_id=i + 1, cycle=i + 1, ts=1000 + 250 * i,
                               cpu_total=cpu, cpu_capacity=800,
                               cpu_single_core=cpu * 8, cpu_user_single_core=cpu * 4,
                               cpu_sys_single_core=cpu * 2) for i, cpu in enumerate(values)]
                return _build_cpu_peaks(db, 0, points, **options)
            # 默认 drop_threshold=20：确认回落降幅仅5不足突降阈值，故期望突降均为0；
            # 突降阈值行为在下方专门断言。
            cases = [
                ([10, 15, 20, 25, 30, 25], [(4, 0, True, True)], 0),
                ([10, 25, 23, 30, 28, 35, 31, 30], [(5, 0, True, True)], 0),
                ([10, 30, 25.01], [(1, 0, False, True)], 0),
                ([10, 30, 25], [(1, 0, True, True)], 0),
                ([10, 10, 20, 30, 30, 25], [(3, 1, True, True)], 0),
                ([10, 30, 25, 20, 20, 40, 35], [(1, 0, True, True), (5, 4, True, True)], 0),
                ([10, 30, 25, 45], [(1, 0, True, True), (3, 2, False, True)], 0),
                ([10, 15, 20], [(2, 0, False, False)], 0),
                ([10, 15, 10], [(1, 0, True, False)], 0),
                ([50, 40, 30], [(0, None, False, False)], 0),
                ([50, 50, 10, 50, 45], [(0, None, False, False), (3, 2, True, True)], 0),
                ([0, 0, 0], [(0, None, False, False)], 0),
                ([0, 19.99, 15], [(1, 0, False, False)], 0),
            ]
            for values, expected, expected_drops in cases:
                with self.subTest(values=values):
                    result = run(values)
                    self.assertEqual([(e['index'], e['valley_index'], e['confirmed'], e['is_rise'])
                                      for e in result['events']], expected)
                    self.assertEqual(result['rise_count'], sum(row[3] for row in expected))
                    self.assertEqual(result['drop_count'], expected_drops)
                    self.assertEqual(len(result['drops']), expected_drops)
                    for drop in result['drops']:
                        self.assertTrue(drop['confirmed'])
                        self.assertLess(drop['peak_index'], drop['index'])
                    self.assertEqual(sum(e['is_maximum'] for e in result['events']), 1)
                    self.assertEqual(result['rise_threshold'], 20)
                    self.assertEqual(result['fall_tolerance'], 5)
                    self.assertEqual(result['drop_threshold'], 20)
            event = run([10, 10, 20, 30, 30, 25])['events'][0]
            self.assertEqual(event['duration_seconds'], 0.5)
            self.assertEqual(event['previous_index'], 1)
            self.assertEqual(event['delta_total'], 20)
            self.assertEqual(event['previous_sample_delta_total'], 10)
            self.assertEqual(event['delta_cpu1c'], 160)
            drop = run([10, 10, 20, 30, 30, 25], drop_threshold=5)['drops'][0]
            self.assertEqual((drop['peak_index'], drop['index']), (3, 5))
            self.assertEqual(drop['delta_cpu1c'], 40)
            self.assertEqual(drop['drop_total'], 5)
            self.assertEqual(drop['duration_seconds'], 0.5)
            custom = run([0, 5, 3], rise_threshold=5, fall_tolerance=2, drop_threshold=2)
            self.assertTrue(custom['events'][0]['confirmed'])
            self.assertEqual(custom['rise_count'], 1)
            self.assertEqual(custom['drop_count'], 1)
            self.assertEqual(custom['fall_tolerance'], 2)
            self.assertEqual(custom['drop_threshold'], 2)
            self.assertEqual(run([0, 5, 0], rise_threshold=6)['rise_count'], 0)
            self.assertEqual(run([0, 5, 0], rise_threshold=6)['drop_count'], 0)  # 默认突降阈值过滤小降幅确认回落。
            self.assertEqual(run([0, 5, 0], rise_threshold=6, drop_threshold=5)['drop_count'], 1)  # 达阈值时无合格上涨仍产出突降。
            # 突降需峰顶到确认回落最低点降幅达到独立阈值，与上涨阈值同口径；
            # fall_tolerance 仅确认峰顶分界，不再单独触发突降。
            self.assertEqual(run([10, 30, 25], drop_threshold=5)['drop_count'], 1)
            self.assertEqual(run([10, 30, 25], drop_threshold=5.01)['drop_count'], 0)
            self.assertEqual(run([10, 30, 25, 20], drop_threshold=10)['drop_count'], 0)  # 确认时最低点仅25，降幅5未达10。
            self.assertEqual(run([10, 30, 15], drop_threshold=10)['drop_count'], 1)  # 确认回落即达阈值。
            self.assertEqual(run([10, 30, 15])['drop_count'], 0)  # 默认阈值20：降幅15仍不足。
            self.assertEqual(run([10, 30, 5])['drop_count'], 1)  # 默认阈值20：降幅25达标。
            self.assertFalse(run([0, 5, 3], fall_tolerance=3)['events'][0]['confirmed'])
            self.assertEqual(run([0, 5, 3], fall_tolerance=3)['drop_count'], 0)
            self.assertTrue(run([0, 0.01, 0], rise_threshold=0.001,
                                fall_tolerance=0.001)['events'][0]['confirmed'])
            # Before qualification a return to the low restarts at the last valley;
            # after qualification, even a dip below it is tolerated until reversal.
            reset = run([10, 12, 10, 30, 25])['events'][0]
            self.assertEqual((reset['index'], reset['valley_index']), (3, 2))
            tolerated = run([10, 15, 9, 25, 15], rise_threshold=5, fall_tolerance=10)['events'][0]
            self.assertEqual((tolerated['index'], tolerated['valley_index'], tolerated['confirmed']), (3, 0, True))
            small = run([10, 12, 10, 11], fall_tolerance=10)['events'][0]
            self.assertEqual((small['index'], small['valley_index'], small['confirmed']), (1, 0, False))
            for name in ('rise_threshold', 'fall_tolerance', 'drop_threshold'):
                for invalid in (0, -1, None, True, False, '5', [], float('nan'), float('inf'), -float('inf'), 10 ** 500):
                    with self.subTest(name=name, invalid=str(invalid)):
                        with self.assertRaises(ValueError):
                            _build_cpu_peaks(db, 0, [], **{name: invalid})
            with self.assertRaises(TypeError):
                _build_cpu_peaks(db, 0, [], 20, 5)

    def test_cpu_peaks_interval_process_union_and_missing_endpoints(self):
        import sqlite3
        from copy import deepcopy
        from perf_report_data import _build_cpu_peaks
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TEMP TABLE report_source (id INTEGER PRIMARY KEY, '
                       'segment, cycle, ts, kind, pid, name, source, line, data)')
            def add(cycle, pid, name, cpu, *, ts=None, segment=0, kind='P'):
                db.execute('INSERT INTO report_source VALUES (NULL,?,?,?,?,?,?,?,?,?)',
                           (segment, cycle, 1000 + cycle if ts is None else ts, kind,
                            pid, name, 'fixture', cycle, json.dumps(dict(cpu1c=cpu))))
            points = [dict(record_id=i, cycle=i, ts=1000 + i, cpu_total=cpu,
                           cpu_capacity=800, cpu_single_core=cpu * 8,
                           cpu_user_single_core=None, cpu_sys_single_core=0,
                           processes=[dict(name='do-not-mutate', pid=999, cpu1c=999)])
                      for i, cpu in enumerate([10, 20, 30, 40, 35], 1)]
            for cycle, cpu in [(1, 0), (2, 100), (3, 100), (4, 30)]:
                add(cycle, 1, 'same', cpu)
            add(1, 2, 'same', 50)
            add(4, 2, 'same', 0)
            add(1, 3, 'zero', 0)
            add(4, 3, 'zero', 0)
            add(2, 4, 'middle', 90)
            add(3, 4, 'middle', 80)
            add(1, 5, 'vanished', 70)
            add(4, 6, 'new', 60)
            add(1, 7, 'invalid-end', 'bad')
            add(2, 7, 'invalid-end', 55)
            add(4, 7, 'invalid-end', None)
            add(1, 8, 'duplicate-end', 1000)
            add(1, 8, 'duplicate-end', 999, ts=9999)
            add(4, 8, 'duplicate-end', 40)
            add(2, 9, 'duplicate-middle', 1000)
            add(2, 9, 'duplicate-middle', None)
            add(2, 10, 'wrong-time', 1000, ts=9999)
            add(2, 11, 'dp-only', 1000, kind='DP')
            add(2, None, 'no-pid', 1000)
            add(2, 12, 'other-segment', 1000, segment=1)
            add(5, 13, 'after-peak', 1000)
            add(2, 14, 'nonfinite', float('inf'))
            add(2, 15, 'middle-zero', 0)
            original = deepcopy(points)
            queries = []
            db.set_trace_callback(queries.append)
            result = _build_cpu_peaks(db, 0, points)
            db.set_trace_callback(None)
            self.assertEqual(len([q for q in queries if 'SELECT' in q.upper()]), 1)
            self.assertEqual(len(result['events']), 1)
            event = result['events'][0]
            self.assertTrue(event['confirmed'])
            processes = event['processes']
            self.assertEqual([p['pid'] for p in processes], [1, 3, 2, 4, 5, 6, 7, 8, 15])
            by_pid = {p['pid']: p for p in processes}
            self.assertEqual((by_pid[1]['cpu1c'], by_pid[1]['previous_cpu1c'], by_pid[1]['delta_cpu1c']), (30, 0, 30))
            self.assertEqual((by_pid[1]['interval_max_cpu1c'], by_pid[1]['interval_max_index'],
                              by_pid[1]['interval_max_ts'], by_pid[1]['interval_max_cycle']), (100, 1, 1002, 2))
            self.assertEqual(by_pid[2]['delta_cpu1c'], -50)
            self.assertEqual(by_pid[3]['delta_cpu1c'], 0)
            for pid in (4, 5, 7, 15):
                self.assertIsNone(by_pid[pid]['cpu1c'])
                self.assertIsNone(by_pid[pid]['delta_cpu1c'])
            for pid in (4, 6, 7, 8, 15):
                self.assertIsNone(by_pid[pid]['previous_cpu1c'])
            self.assertEqual(by_pid[15]['interval_max_cpu1c'], 0)
            self.assertTrue(all(p['name'] and p['pid'] is not None for p in processes))
            for before, after in zip(original, points):
                self.assertEqual(before, {k: v for k, v in after.items() if k != 'peak_comparable'})

    def test_cpu_peaks_drop_attribution_and_report_rendering(self):
        import sqlite3
        from copy import deepcopy
        from perf_report_data import _build_cpu_peaks, build_report_data
        from perf_report_ui import render_document, prepare_display
        totals = [10, 40, 39, 38, 15, 60, 35]
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TEMP TABLE report_source (id INTEGER PRIMARY KEY, '
                       'segment, cycle, ts, kind, pid, name, source, line, data)')
            def add(cycle, pid, name, cpu, *, ts=None, segment=0, kind='P'):
                db.execute('INSERT INTO report_source VALUES (NULL,?,?,?,?,?,?,?,?,?)',
                           (segment, cycle, 1000 + cycle if ts is None else ts, kind,
                            pid, name, 'fixture', cycle, json.dumps(dict(cpu1c=cpu))))
            points = [dict(record_id=i, cycle=i, ts=1000 + i, cpu_total=cpu,
                           cpu_capacity=800, cpu_single_core=cpu * 8,
                           cpu_user_single_core=cpu * 4, cpu_sys_single_core=cpu * 2,
                           processes=[dict(name='do-not-mutate', pid=999, cpu1c=999)])
                      for i, cpu in enumerate(totals, 1)]
            # Drop 1 spans cycles 2..5 (peak 40 → low 15, drop 25); drop 2 spans cycles 6..7 (peak 60 → low 35, drop 25).
            for cycle, cpu in [(2, 200), (3, 150), (4, 100), (5, 50)]:
                add(cycle, 1, 'big-drop', cpu)
            for cycle, cpu in [(2, 80), (3, 10), (4, 80), (5, 80)]:
                add(cycle, 2, 'mid-dip', cpu)
            add(2, 3, 'riser', 10); add(5, 3, 'riser', 60)
            add(2, 4, 'steady-zero', 0); add(5, 4, 'steady-zero', 0)
            add(2, 5, 'missing-low', 90)
            add(5, 6, 'missing-peak', 70)
            add(2, 8, '<hostile>', 30); add(5, 8, '<hostile>', 30)
            add(6, 7, 'second-drop', 100); add(7, 7, 'second-drop', 20)
            original = deepcopy(points)
            result = _build_cpu_peaks(db, 0, points)
            self.assertEqual(result['rise_count'], 2)
            self.assertEqual(result['drop_count'], 2)
            self.assertEqual([(e['index'], e['valley_index'], e['confirmed']) for e in result['events']],
                             [(1, 0, True), (5, 4, True)])
            first, second = result['drops']
            self.assertEqual((first['index'], first['peak_index'], first['record_id'],
                              first['peak_record_id']), (4, 1, 5, 2))
            self.assertTrue(first['confirmed'])
            self.assertEqual((first['peak_cpu1c'], first['cpu1c'], first['delta_cpu1c']), (320, 120, 200))
            self.assertEqual(first['drop_total'], 25)
            self.assertEqual((first['delta_user'], first['delta_sys']), (100, 50))
            self.assertEqual(first['duration_seconds'], 0.003)  # 毫秒级时长按实测保留
            self.assertEqual((second['index'], second['peak_index'], second['duration_seconds'],
                              second['delta_cpu1c'], second['drop_total']), (6, 5, 0.001, 200, 25))
            processes = first['processes']
            self.assertEqual([p['name'] for p in processes],
                             ['big-drop', '<hostile>', 'mid-dip', 'steady-zero', 'riser',
                              'missing-peak', 'missing-low'])
            by_name = {p['name']: p for p in processes}
            self.assertEqual((by_name['big-drop']['peak_cpu1c'], by_name['big-drop']['cpu1c'],
                              by_name['big-drop']['delta_cpu1c']), (200, 50, 150))
            self.assertEqual((by_name['big-drop']['interval_min_cpu1c'], by_name['big-drop']['interval_min_index'],
                              by_name['big-drop']['interval_min_ts'], by_name['big-drop']['interval_min_cycle']),
                             (50, 4, 1005, 5))
            self.assertEqual(by_name['mid-dip']['delta_cpu1c'], 0)  # 端点相同但中途下探仍保留
            self.assertEqual(by_name['mid-dip']['interval_min_cpu1c'], 10)
            self.assertEqual(by_name['riser']['delta_cpu1c'], -50)  # 区间上升进程保留
            self.assertEqual(by_name['steady-zero']['delta_cpu1c'], 0)
            self.assertIsNone(by_name['missing-low']['cpu1c'])  # 谷底端点缺失不补零
            self.assertIsNone(by_name['missing-low']['delta_cpu1c'])
            self.assertIsNone(by_name['missing-peak']['peak_cpu1c'])  # 峰顶端点缺失保留
            self.assertIsNone(by_name['missing-peak']['delta_cpu1c'])
            self.assertEqual(by_name['missing-peak']['cpu1c'], 70)
            self.assertEqual([p['name'] for p in second['processes']], ['second-drop'])
            self.assertEqual((second['processes'][0]['peak_cpu1c'], second['processes'][0]['cpu1c'],
                              second['processes'][0]['delta_cpu1c']), (100, 20, 80))
            for before, after in zip(original, points):
                self.assertEqual(before, {k: v for k, v in after.items() if k != 'peak_comparable'})
        # 报告渲染：突降表格与上涨表格并列展示。
        rows = []
        for i, (total, user, kernel) in enumerate([(10, 4, 2), (40, 16, 8), (39, 15, 8),
                                                   (38, 15, 8), (15, 6, 3), (60, 24, 12), (35, 14, 7)]):
            ts = 1000 + i
            rows.append(f'S,{ts},7,{total},{user},{kernel},0,1,100,200,100\n')
            # P 行紧跟同周期 S 行，store 按相邻关系归属周期。
            if ts == 1001:  # 峰顶：drop1 起点
                rows.append(self.p(ts, pid=1, name='big-drop', cpu1c=200))
                rows.append(self.p(ts, pid=2, name='<hostile>', cpu1c=60))
            elif ts == 1004:  # 谷底：drop1 终点
                rows.append(self.p(ts, pid=1, name='big-drop', cpu1c=50))
                rows.append(self.p(ts, pid=2, name='<hostile>', cpu1c=20))
            elif ts == 1005:  # 峰顶：drop2 起点
                rows.append(self.p(ts, pid=3, name='second-drop', cpu1c=100))
            elif ts == 1006:  # 谷底：drop2 终点
                rows.append(self.p(ts, pid=3, name='second-drop', cpu1c=20))
        data = build_report_data(self.store, self.load(''.join(rows)), include_full_system=True)
        system = data['systems'][0]
        peaks = system['cpu_peaks']
        self.assertEqual(peaks['rise_count'], 2)
        self.assertEqual(peaks['drop_count'], 2)
        self.assertEqual([(d['index'], d['peak_index'], d['delta_cpu1c'], d['duration_seconds'])
                          for d in peaks['drops']], [(4, 1, 200, 0.003), (6, 5, 200, 0.001)])
        self.assertEqual([(p['name'], p['delta_cpu1c']) for p in peaks['drops'][0]['processes']],
                         [('big-drop', 150), ('<hostile>', 40)])
        self.assertEqual(prepare_display(data)['systems'][0]['cpu_peaks'], peaks)
        html = render_document(data)
        self.assertIn('<details class="panel"><summary>峰值分析 · 谷底到峰顶与峰顶到谷底</summary>', html)
        self.assertIn('突降区间 2 次', html)
        table = html.split('<div class="data-table" data-table="cpu-drops">', 1)[1].split('</table>', 1)[0]
        self.assertEqual(table.count('<th scope="col">'), 9)
        self.assertIn('峰顶 / 谷底时间', table)
        self.assertIn('突降秒数', table)
        self.assertIn('突降 · 已确认', table)
        self.assertIn('下降 150.00', table)
        self.assertIn('下降 40.00', table)
        self.assertIn('区间最低', table)
        self.assertIn('&lt;hostile&gt;', table)
        self.assertNotIn('<hostile>', table)
        self.assertIn('<td data-sort="0.003">0.003</td>', table)
        self.assertIn('<td data-sort="0.001">0.001</td>', table)

    def test_cpu_peaks_block_candidates_and_isolated_processes(self):
        import sqlite3
        from perf_report_data import _build_cpu_peaks
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TEMP TABLE report_source (id INTEGER PRIMARY KEY, '
                       'segment, cycle, ts, kind, pid, name, source, line, data)')
            def points(spec):
                return [dict(record_id=i + 1, cycle=cycle, ts=1000 + cycle,
                             cpu_total=cpu, cpu_capacity=800, cpu_single_core=None,
                             cpu_user_single_core=None, cpu_sys_single_core=None)
                        for i, (cycle, cpu) in enumerate(spec)]
            timeline = points([(1, 0), (2, 30), (4, 5), (5, 35), (6, 30)])
            for cycle in (1, 2, 3, 4, 5, 6):
                db.execute('INSERT INTO report_source VALUES (NULL,?,?,?,?,?,?,?,?,?)',
                           (0, cycle, 1000 + cycle, 'P', cycle, 'p', 'fixture', 1,
                            json.dumps(dict(cpu1c=cycle * 10))))
            result = _build_cpu_peaks(db, 0, timeline)
            self.assertEqual([(e['index'], e['valley_index'], e['confirmed'])
                              for e in result['events']], [(1, 0, False), (3, 2, True)])
            self.assertEqual([p['peak_comparable'] for p in timeline], [False, True, False, True, True])
            self.assertEqual([[p['pid'] for p in e['processes']] for e in result['events']], [[2, 1], [5, 4]])
            isolated = _build_cpu_peaks(db, 0, points([(1, 100), (2, 10), (3, 20)]))['events'][0]
            self.assertIsNone(isolated['valley_index'])
            self.assertEqual([p['pid'] for p in isolated['processes']], [1])
            self.assertIsNone(isolated['processes'][0]['previous_cpu1c'])
            self.assertIsNone(isolated['processes'][0]['delta_cpu1c'])
            duplicate = _build_cpu_peaks(db, 0, points([(1, 10), (2, 100), (2, 50)]))['events'][0]
            self.assertEqual(duplicate['processes'], [])
            self.assertIsNone(duplicate['valley_index'])
            queries = []
            db.set_trace_callback(queries.append)
            result = _build_cpu_peaks(db, 0, points([(i, 30 if i % 2 == 0 else 0)
                                                   for i in range(1, 1002)]))
            db.set_trace_callback(None)
            self.assertEqual(result['rise_count'], 500)
            self.assertTrue(all(e['confirmed'] for e in result['events']))
            self.assertEqual(len([q for q in queries if 'SELECT' in q.upper()]), 1)

    def test_exceedance_timeline_tooltip_interaction(self):
        source = Path('report_assets/report.js').read_text(encoding='utf-8')
        prefix = source[:source.index('  const observer =')]
        tooltip = source[source.index('  function overlayTooltip('):source.index('  function plotOverlay(')]
        plot = source[source.index('  function plotExceedances('):source.index('  function setupSegment(')]
        harness = """
const assert = require('node:assert/strict');
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.style = {}; this.textContent = ''; }
  append(...items) { this.children.push(...items); }
  set innerHTML(value) { throw Error('unsafe HTML'); }
}
global.document = {
  getElementById: () => ({textContent:JSON.stringify({process_fields:[], full_cycle_schema:[], cycle_axis_schema:[]})}),
  createElement: tag => new Element(tag),
  documentElement:{classList:{add(){}},clientWidth:1000,clientHeight:800}
};
"""
        checks = """
let option;
function draw(node, value) { option = value; }
const hostile = '<img src=x onerror=alert(1)>';
const processes = Array.from({length:12}, (_, i) => ({pid:i+1,name:i === 11 ? hostile : 'proc'+i,cpu1c:i*10}));
processes.push({pid:99,name:'missing',cpu1c:null});
const timeline = Array.from({length:205}, (_, i) => ({ts:1000,cycle:i+1,record_id:i+1,
  cpu_total:91,cpu_single_core:728,cpu_capacity:800,processes}));
timeline[0] = {...timeline[0],cpu_total:85,cpu_single_core:680};
timeline[1] = {...timeline[1],cpu_total:85.01,cpu_single_core:680.08};
timeline[2] = {...timeline[2],cpu_total:null,cpu_single_core:null};
timeline[3] = {...timeline[3],cpu_total:96,cpu_single_core:768};
timeline[4] = {...timeline[4],cpu_total:100,cpu_single_core:800,processes:[]};
const system = {cpu_exceedances:{timeline,total:203,thresholds:[{threshold:85}]}};
plotExceedances({},system);
assert.equal(option.tooltip.trigger,'item');
assert.equal(option.tooltip.enterable,true);
assert.equal(option.xAxis.data.length,205);
assert.equal(new Set(option.xAxis.data).size,205);
assert.equal(option.xAxis.axisLabel.formatter('0'),option.xAxis.axisLabel.formatter('204'));
assert.equal(option.series[0].data[0].value,null);
assert.equal(option.series[0].data[1].value,680.08);
assert.equal(option.series[0].data[2].value,null);
assert.equal(option.series[0].data[3].itemStyle.color,'#f97316');
assert.equal(option.series[0].data[4].itemStyle.color,'#dc2626');
assert.equal(option.series[0].data[204].value,728);
assert.deepEqual(option.dataZoom.map(z=>z.type),['slider']);
assert.equal(option.dataZoom[0].filterMode,'none');
assert.equal(option.tooltip.formatter({dataIndex:0}),'');
assert.equal(option.tooltip.formatter({dataIndex:2}),'');
const box = option.tooltip.formatter({dataIndex:204});
const text = node => [node.textContent,...node.children.map(text)].join('|');
const value = text(box);
assert.ok(value.includes('周期 205'));
assert.ok(value.includes('当时有效进程 12 个'));
assert.ok(value.includes('1. '+hostile));
assert.ok(value.includes('12. proc0'));
assert.ok(value.indexOf('1. '+hostile) < value.indexOf('12. proc0'));
assert.ok(value.includes('680.00%'));
assert.ok(!value.includes('missing'));
assert.ok(text(option.tooltip.formatter({dataIndex:4})).includes('无有效进程样本'));
assert.equal(processes[0].pid,1);
plotExceedances({}, {cpu_exceedances:{timeline:[],thresholds:[{threshold:85}],total:0}});
assert.ok(option.title.text.includes('85.00%'));
// Peak markers retain exact sample identity and all processes beyond the summary limit.
system.cpu_peaks = {events:[{index:204,is_rise:true,is_maximum:true,previous_index:200,valley_index:200,
  duration_seconds:4,confirmed:true,previous_sample_delta_total:2,delta_cpu1c:160,
  delta_total:20,delta_user:48,delta_sys:104,
  processes:[...processes.map(p=>({...p,previous_cpu1c:p.cpu1c === null ? null : p.cpu1c/2,
    delta_cpu1c:p.cpu1c === null ? null : p.cpu1c/2})),
    {pid:50,name:'larger-rise',cpu1c:70,previous_cpu1c:0,delta_cpu1c:70},
    {pid:51,name:'falling',cpu1c:200,previous_cpu1c:210,delta_cpu1c:-10},
    {pid:52,name:'no-before',cpu1c:300,previous_cpu1c:null,delta_cpu1c:null},
    {pid:53,name:'unchanged-busy',cpu1c:400,previous_cpu1c:400,delta_cpu1c:0}]}]};
timeline.forEach((p,i)=>Object.assign(p,{peak_comparable:i!==0 && i!==3,
  cpu_user_single_core:120,cpu_sys_single_core:240,cpu_irq_single_core:8,cpu_iow_single_core:0}));
let peakBounds = {left:100,top:100,right:1000};
let movePointer, pointerListeners = 0;
const peakNode = {getBoundingClientRect:()=>peakBounds, addEventListener(type, listener, capture) {
  assert.equal(type,'mousemove');
  assert.equal(capture,true);
  movePointer = listener;
  pointerListeners++;
}};
plotCpuPeaks(peakNode,system);
plotCpuPeaks(peakNode,system);
assert.equal(pointerListeners,1); // Redraws must not accumulate pointer handlers.
assert.equal(option.tooltip.trigger,'axis');
assert.equal(option.tooltip.enterable,true);
assert.equal(option.tooltip.hideDelay,1000); // Allow crossing the gap before entering the card.
const position = point => option.tooltip.position(point,[],null,null,{contentSize:[560,600]});
assert.deepEqual(position([20,10]),[32,-14]);
assert.deepEqual(position([23,10]),[32,-14]); // Freeze only near the entry edge.
assert.deepEqual(position([800,400]),[228,88]); // Follow and flip left near the right edge.
peakBounds = {left:0,top:0,right:1000};
assert.deepEqual(position([20,10]),[32,12]); // Fullscreen uses current bounds.
peakBounds = {left:100,top:700,right:1100};
assert.deepEqual(position([20,10]),[32,-512]); // Remain inside the viewport after scrolling.
peakBounds = {left:20,top:-100,right:340};
document.documentElement.clientWidth = 360;
document.documentElement.clientHeight = 300;
assert.deepEqual(option.tooltip.position([10,10],[],null,null,{contentSize:[332,272]}),[-8,112]);
document.documentElement.clientWidth = 1000;
document.documentElement.clientHeight = 800;
assert.equal(option.xAxis.data.length,205);
assert.equal(option.series.length,8);
assert.deepEqual(option.series[0].data.slice(2,5),[['2',null],['3',null],['3',768]]);
assert.deepEqual(option.series[5].data,[['204',728]]);
assert.deepEqual(option.series[6].data,[['204',728]]);
assert.equal(option.xAxis.axisPointer.animation,false);
for (const series of option.series.slice(5)) {
  assert.equal(series.tooltip.trigger,'item');
  assert.equal(series.z,5); // Markers must win hit testing over the lines.
}
assert.equal(option.dataZoom[0].filterMode,'none');
assert.equal(option.series[0].markArea.silent,true);
assert.deepEqual(option.series[0].markArea.data.map(pair=>pair.map(p=>p.xAxis)),[['200','204']]);
assert.equal(option.series[0].markArea.data[0][0].itemStyle.borderType,'solid');
const peakText = text(option.tooltip.formatter([{axisValue:'204',dataIndex:0}]));
for (const expected of ['周期 205','用户态','内核态 sys','中断 irq+softirq','iowait',
  '区间关联进程 14 个 · 净增量降序，端点不可比置后',
  '谷底 · 周期 201','上涨时长','4 秒','已回落确认','谷底→峰顶总增量 · 单核',
  '+160.00 个百分点','辅助：较前一周期 · 满载100%','+2.00 个百分点',
  '1. larger-rise','2. '+hostile,'12. proc1','13. falling','14. no-before','谷底 %','0%','+70.00',
  '+20.00 个百分点','+104.00 个百分点','-10.00']) {
  assert.ok(peakText.includes(expected),expected);
}
for (const hidden of ['missing','proc0','unchanged-busy','仅显示较上一周期','仅为同时发生','不能据此确认','+-10.00']) {
  assert.ok(!peakText.includes(hidden),hidden);
}
assert.ok(peakText.indexOf('1. larger-rise') < peakText.indexOf('2. '+hostile));
const peakBox = option.tooltip.formatter([{axisValue:'204'}]);
const processList = peakBox.children[1].children.find(n=>n.className === 'peak-process-list peak-tooltip-processes');
assert.equal(processList.children.length,15); // Header plus rising, falling and incomparable processes.
assert.deepEqual(processList.children[13].children.map(n=>n.textContent),['13. falling','51','200.00%','210.00%','-10.00']);
assert.deepEqual(processList.children[14].children.map(n=>n.textContent),['14. no-before','52','300.00%','—','—']);
assert.ok(processList.children.every(row=>row.children.length===5));
assert.deepEqual(processList.children[1].children.map(n=>n.textContent),['1. larger-rise','50','70.00%','0%','+70.00']);
const originalProcesses = system.cpu_peaks.events[0].processes;
assert.equal(originalProcesses[0].name,'proc0'); // Filtering/sorting must not mutate report data.
system.cpu_peaks.events[0].processes = originalProcesses.filter(p=>!(p.delta_cpu1c > 0));
const nonRisingText = text(option.tooltip.formatter([{axisValue:'204'}]));
assert.ok(nonRisingText.includes('1. falling'));
assert.ok(nonRisingText.includes('2. no-before'));
system.cpu_peaks.events[0].processes = [
  {pid:60,name:'falls-to-zero',cpu1c:0,previous_cpu1c:10,delta_cpu1c:-10},
  {pid:61,name:'new-zero',cpu1c:0,previous_cpu1c:null,delta_cpu1c:null}];
const zeroCurrentText = text(option.tooltip.formatter([{axisValue:'204'}]));
assert.ok(zeroCurrentText.includes('1. falls-to-zero'));
assert.ok(zeroCurrentText.includes('2. new-zero'));
system.cpu_peaks.events[0].processes = originalProcesses.filter(p=>p.delta_cpu1c === 0 || p.cpu1c === null);
assert.ok(text(option.tooltip.formatter([{axisValue:'204'}])).includes('无净变化、中途冲高或端点不可比的有效进程'));
system.cpu_peaks.events[0].processes = [
  {pid:70,name:'mid-spike',cpu1c:10,previous_cpu1c:10,delta_cpu1c:0,
    interval_max_cpu1c:180,interval_max_ts:2000,interval_max_cycle:202},
  {pid:71,name:'missing-end',cpu1c:null,previous_cpu1c:10,delta_cpu1c:null,
    interval_max_cpu1c:90,interval_max_ts:2000,interval_max_cycle:202},
  {pid:72,name:'mid-only',cpu1c:null,previous_cpu1c:null,delta_cpu1c:null,
    interval_max_cpu1c:100,interval_max_ts:2000,interval_max_cycle:202},
  {pid:73,name:'steady',cpu1c:10,previous_cpu1c:10,delta_cpu1c:0,interval_max_cpu1c:10}];
const intervalText = text(option.tooltip.formatter([{axisValue:'204'}]));
for (const expected of ['1. mid-spike','2. mid-only','3. missing-end','区间最高 180.00%','周期 202']) {
  assert.ok(intervalText.includes(expected),expected);
}
assert.ok(!intervalText.includes('steady'));
system.cpu_peaks.events[0].processes = originalProcesses;
assert.equal(text(option.tooltip.formatter({value:['204',728]})),peakText);
assert.ok(text(option.tooltip.formatter([{axisValue:'203'}])).includes('非上涨峰顶、整段最高点或突降谷底'));
// Drop events add a valley scatter, a blue mark area and their own tooltip.
system.cpu_peaks.drops = [{index:203,peak_index:201,record_id:204,peak_record_id:202,confirmed:true,
  peak_cpu1c:700,cpu1c:600,delta_cpu1c:100,drop_total:12.5,delta_user:40,delta_sys:50,duration_seconds:2,
  processes:[{pid:80,name:'dropper',cpu1c:30,peak_cpu1c:200,delta_cpu1c:170,interval_min_cpu1c:20,interval_min_ts:2000,interval_min_cycle:203},
    {pid:81,name:'riser',cpu1c:90,peak_cpu1c:10,delta_cpu1c:-80,interval_min_cpu1c:10,interval_min_ts:2000,interval_min_cycle:202},
    {pid:82,name:'steady',cpu1c:50,peak_cpu1c:50,delta_cpu1c:0,interval_min_cpu1c:5,interval_min_ts:2000,interval_min_cycle:202},
    {pid:83,name:'missing-low',cpu1c:null,peak_cpu1c:60,delta_cpu1c:null,interval_min_cpu1c:60,interval_min_ts:2000,interval_min_cycle:202},
    {pid:84,name:'missing-peak',cpu1c:70,peak_cpu1c:null,delta_cpu1c:null,interval_min_cpu1c:70,interval_min_ts:2000,interval_min_cycle:203}]}];
plotCpuPeaks(peakNode, system);
assert.deepEqual(option.series[7].data,[['203',728]]);
assert.deepEqual(option.series[0].markArea.data.map(pair=>pair.map(p=>p.xAxis)),[['200','204'],['201','203']]);
assert.equal(option.series[0].markArea.data[1][0].itemStyle.borderColor,'#38bdf866');
const dropBox = option.tooltip.formatter([{axisValue:'203'}]);
const dropText = text(dropBox);
for (const expected of ['峰顶到谷底突降 · 已回落确认','峰顶 · 周期 202','峰顶 CPU · 单核','突降时长','2 秒',
  '峰顶→谷底降幅 · 单核','下降 100.00 个百分点','峰顶→谷底降幅 · 满载100%','下降 12.50 个百分点',
  '用户态区间降幅 · 单核','下降 40.00 个百分点','内核态区间降幅 · 单核','下降 50.00 个百分点',
  '区间关联进程 5 个 · 降幅降序，端点不可比置后','应用 / 进程及区间最低','峰顶 %','谷底 %','降幅 · 百分点',
  '1. dropper','2. steady','3. riser','4. missing-low','5. missing-peak',
  '区间最低 20.00%','上升 80.00 个百分点','0 个百分点']) {
  assert.ok(dropText.includes(expected),expected);
}
for (const hidden of ['非上涨峰顶、整段最高点或突降谷底','下降 -80.00','仅显示较上一周期','不能据此确认','±80.00']) {
  assert.ok(!dropText.includes(hidden),hidden);
}
assert.ok(dropText.indexOf('1. dropper') < dropText.indexOf('2. steady'));
assert.ok(dropText.indexOf('2. steady') < dropText.indexOf('3. riser'));
const dropList = dropBox.children[1].children.find(n=>n.className === 'peak-process-list peak-tooltip-processes');
assert.equal(dropList.children.length,6); // Header plus dropped, steady, rising and incomparable processes.
assert.deepEqual(dropList.children[1].children.map(n=>n.textContent),['1. dropper','80','200.00%','30.00%','下降 170.00 个百分点']);
assert.deepEqual(dropList.children[3].children.map(n=>n.textContent),['3. riser','81','10.00%','90.00%','上升 80.00 个百分点']);
assert.deepEqual(dropList.children[4].children.map(n=>n.textContent),['4. missing-low','83','60.00%','—','—']);
assert.ok(dropList.children.every(row=>row.children.length===5));
assert.equal(system.cpu_peaks.drops[0].processes[0].name,'dropper'); // Filtering/sorting must not mutate report data.
// Zero-delta without a mid-interval dip is hidden; only true drops remain.
system.cpu_peaks.drops[0].processes = [{pid:90,name:'flat',cpu1c:50,peak_cpu1c:50,delta_cpu1c:0,interval_min_cpu1c:50}];
assert.ok(text(option.tooltip.formatter([{axisValue:'203'}])).includes('无降幅、中途下探或端点不可比的有效进程'));
system.cpu_peaks.drops[0].processes = [{pid:91,name:'mid-dip',cpu1c:50,peak_cpu1c:50,delta_cpu1c:0,interval_min_cpu1c:5}];
const midDipText = text(option.tooltip.formatter([{axisValue:'203'}]));
assert.ok(midDipText.includes('1. mid-dip'));
assert.ok(midDipText.includes('区间最低 5.00%'));
delete system.cpu_peaks.drops;
plotCpuPeaks(peakNode, system);
assert.deepEqual(option.series[7].data,[]);
assert.deepEqual(option.series[0].markArea.data.map(pair=>pair.map(p=>p.xAxis)),[['200','204']]);
assert.equal(option.tooltip.formatter([]),'');
// Scatter-local and gap-shifted indices must never replace the original category.
const itemBox = option.tooltip.formatter({data:['204',728],value:['3',768],dataIndex:0});
assert.equal(text(itemBox),peakText);
assert.strictEqual(option.tooltip.formatter({value:['204',728],dataIndex:0}),itemBox);
assert.strictEqual(option.tooltip.formatter([{axisValue:'204',dataIndex:205}]),itemBox);
for (const bad of [null,undefined,'', ' ',false,{},-1,205,1.5,'invalid']) {
  assert.equal(option.tooltip.formatter({data:[bad,728],dataIndex:204}),'');
  assert.equal(option.tooltip.formatter([{axisValue:bad,dataIndex:204}]),'');
}
assert.equal(option.tooltip.formatter({dataIndex:204}),'');
itemBox.getBoundingClientRect = () => ({left:200,right:760,top:100,bottom:700,width:560,height:600});
for (const x of [186,195,210,760,774]) {
  movePointer({clientX:x,clientY:120});
  assert.strictEqual(option.tooltip.formatter([{axisValue:'203'}]),itemBox);
}
assert.equal(option.tooltip.formatter([]),'');
// Explicit item hits override the bridge even while the pointer is inside it.
assert.ok(text(option.tooltip.formatter({data:['3',768],dataIndex:0})).includes('周期 4'));
for (const [x,y] of [[185,120],[775,120],[200,99],[200,701]]) {
  const selected = option.tooltip.formatter({data:['204',728]});
  selected.getBoundingClientRect = itemBox.getBoundingClientRect;
  movePointer({clientX:x,clientY:y});
  assert.ok(text(option.tooltip.formatter([{axisValue:'203'}])).includes('周期 204'));
}
const hiddenBox = option.tooltip.formatter({data:['204',728]});
hiddenBox.getBoundingClientRect = () => ({left:200,right:760,top:100,bottom:700,width:0,height:0});
movePointer({clientX:195,clientY:120});
assert.ok(text(option.tooltip.formatter([{axisValue:'203'}])).includes('周期 204'));
// Exercise the shipped ECharts renderer, not just the option builder.
const tooltipDocument = global.document;
delete global.document; // Use ECharts' Node SSR environment rather than the tooltip DOM stub.
const echarts = require(process.cwd() + '/report_assets/vendor/echarts.min.js');
const chart = echarts.init(null,null,{renderer:'svg',ssr:true,width:1000,height:500});
chart.setOption({...option,animation:false,tooltip:{show:false}});
const plotted = chart.getModel().getSeriesByIndex(0).getData();
assert.equal(plotted.get('x',4),3);
assert.equal(plotted.get('y',4),768);
assert.ok(Number.isNaN(plotted.get('y',3))); // Null separator survives category parsing.
assert.ok(chart.renderToSVGString().includes('<svg'));
chart.dispose();
global.document = tooltipDocument;
const durationEvent = {...system.cpu_peaks.events[0],duration_seconds:0.003,confirmed:false};
plotCpuPeaks({}, {...system,cpu_peaks:{events:[durationEvent]}});
const durationText = text(option.tooltip.formatter([{axisValue:'204'}]));
assert.ok(durationText.includes('0.003 秒'));
assert.ok(durationText.includes('未确认（连续块结束）'));
assert.equal(option.series[0].markArea.data[0][0].itemStyle.borderType,'dashed');
plotCpuPeaks({}, {...system,cpu_peaks:{events:[{...durationEvent,valley_index:null,is_rise:false}]}});
assert.ok(text(option.tooltip.formatter([{axisValue:'204'}])).includes('无可比谷底 · 仅整段最高点'));
assert.equal(option.series[0].markArea.data.length,0);
plotCpuPeaks({}, {cpu_exceedances:{timeline:[]},cpu_peaks:{events:[]}});
assert.ok(option.title.text.includes('无可用单核系统 CPU 样本'));
})();
"""
        self.run_report_script(harness + prefix + tooltip + plot + checks)

    def test_top_offline_cycle_axes_and_boundaries(self):
        from copy import deepcopy
        from perf_report_data import build_report_data
        from perf_report_ui import render_document as standard_document
        from perf_report_compact import render_document as compact_document

        sid = self.load(self.s(1) + self.p(1, cpu1c=0, rss_kb=1024))
        source = build_report_data(self.store, sid, include_full_system=True)
        source['session']['summary']['source_format'] = 'top'
        standard_html = standard_document(deepcopy(source))
        compact_html = compact_document(deepcopy(source))
        standard = ReportMarkup(standard_html).payload()
        compact = ReportMarkup(compact_html).payload()
        for html in (standard_html, compact_html):
            self.assertIn('横轴显示小时:分钟:秒（本机时间，按原始周期等距）', html)
            self.assertNotIn('横轴为原始采样周期 cycle', html)
        schema = {field: i for i, field in enumerate(source['full_cycle_schema'])}
        self.assertEqual(compact['processes'][0]['chart_samples'], [
            [row[schema[f]] for f in ('cycle', 'ts', 'cpu1c', 'rss_kb', 'pids')]
            for row in source['processes'][0]['full_cycles']])
        self.assertTrue(all(len(row) == 4 for row in compact['systems'][0]['chart_samples']))
        shared = Path('report_assets/report.js').read_text(encoding='utf-8')
        shared = shared[shared.index('  const topCycles ='):shared.index('  function setupFocusTable')]
        compact_js = Path('report_assets/report_compact.js').read_text(encoding='utf-8')
        compact_js = compact_js[:compact_js.index("  plot('system-cpu'")]
        harness = """
const assert = require('node:assert/strict');
global.window = {};
class Node {
  constructor() { this.children=[]; this.style={}; this.dataset={}; this.textContent=''; }
  append(...nodes) { this.children.push(...nodes); }
  querySelector() { return this.children[0]; }
  querySelectorAll() { return []; }
  getClientRects() { return []; }
}
global.document = {
  getElementById: () => ({textContent:JSON.stringify(input)}),
  createElement: () => new Node(), documentElement:{classList:{add(){}}}
};
"""
        script = 'const input = ' + json.dumps(standard) + ';\nconst data = input;\n' + harness + shared
        script += """
window.shared = {data,valid,fmt,scaleMetric,metric,exactStats,processLabel,el,draw};
window.api = {lineSeries,systemPoints,fullPoints,draw,instances,overlayStream,overlayTooltip,mergeFull};
"""
        script += compact_js + '\nreturn {curves,sampleTooltip}; };\n'
        script += """
const api = window.api, shared = window.shared;
const point = (cycle, changes={}) => ({segment:0,cycle,ts:1234,cpu1c:cycle%3,
  rss_kb:1024,pids:[1],_run_cpu1c:cycle,...changes});
const continuous = Array.from({length:721},(_,i)=>point(i+41));
const run = points => api.lineSeries(points,'cpu1c','CPU','red');
const flat = series => series.flatMap(s=>s.data);
const snapshot = JSON.stringify(continuous);
assert.equal(run(continuous).length,1);
assert.equal(flat(run(continuous)).length,721);
assert.deepEqual(flat(run(continuous))[0],[41,2,1234]);
assert.equal(JSON.stringify(continuous),snapshot); // Python run markers are not mutated.
const compactRun = points => {
  const process = {id:'proc',name:'a',segment:0,pids:[1],chart_samples:
    points.map(p=>[p.cycle,p.ts,p.cpu1c,p.rss_kb,p.pids])};
  const system = {id:'sys',segment:0,metrics:{},chart_samples:[[41,1234,9,1]]};
  shared.data.processes = [process];
  return {process, system, compact:window.setupCompactReport(system,shared)};
};
const full = compactRun(continuous);
assert.equal(full.compact.curves(full.process,'cpu1c','CPU','red').length,1);
assert.deepEqual(flat(full.compact.curves(full.process,'cpu1c','CPU','red')),flat(run(continuous)));
// Both implementations preserve valid observations, but never bridge bad boundaries.
const cases = [
  [[point(41),point(43)],2,2],
  [[point(41),point(42,{ts:1233})],2,2],
  [[point(41),point(42,{pids:[2]})],2,2],
  [[point(41),point(42,{pids:null}),point(43)],3,3],
  [[point(41),point(42,{cpu1c:null}),point(43)],2,2],
  [[point(41),point(42,{ts:null}),point(43)],2,2],
  [[point(41),point(41.5),point(42)],2,2],
  [[point(41),point(42),point(42,{cpu1c:null}),point(43)],3,3],
  [[point(41),point(42),point(42),point(43)],4,4],
];
for (const [points,count,groups] of cases) {
  const c = compactRun(points);
  for (const series of [run(points),c.compact.curves(c.process,'cpu1c','CPU','red')]) {
    assert.equal(flat(series).length,count);
    assert.equal(series.length,groups);
  }
}
assert.equal(run([point(41),point(42,{segment:1})]).length,2);
const systemSource = {segment:0,full_points:continuous.map(p=>({...p,cpu_single_core:p.cpu1c})),
  series:{points:[]}};
const systemSnapshot = JSON.stringify(systemSource);
assert.equal(flat(api.lineSeries(api.systemPoints(systemSource),'cpu_total','CPU','red',1,0,true)).length,721);
assert.equal(api.lineSeries(api.systemPoints(systemSource),'cpu_total','CPU','red',1,0,true).length,1);
assert.equal(JSON.stringify(systemSource),systemSnapshot);
const member = (pids) => ({segment:0,full_cycles:pids.map((pid,i)=>shared.data.full_cycle_schema.map(
  f=>({...point(41+i),pids:[pid]})[f] ?? null))});
const mergeSystem = {segment:0,cycle_axis:[41,42].map(cycle=>shared.data.cycle_axis_schema.map(
  f=>({cycle,ts:1234})[f] ?? null))};
assert.equal(run(api.fullPoints(member([1,1]))).length,1);
assert.equal(run(api.mergeFull(mergeSystem,[member([1,1]),member([2,2])]).points).length,1);
assert.equal(run(api.mergeFull(mergeSystem,[member([1,2]),member([2,1])]).points).length,2);
const chart = new Node();
api.draw(chart,{series:run(continuous)});
const option = api.instances.get(chart).option;
assert.equal(option.xAxis.type,'value');
assert.equal(option.xAxis.name,'真实时间（本机，按周期等距）');
assert.equal(option.xAxis.minInterval,1);
const date = new Date(1234), pad = n=>String(n).padStart(2,'0');
const time = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
assert.equal(option.xAxis.axisLabel.formatter(41),time);
assert.equal(option.dataZoom.find(z=>z.type==='slider').labelFormatter(41),time);
const show = cycle => option.tooltip.formatter([{axisValue:cycle,seriesName:'CPU',data:[42,999,0]}]);
assert.ok(show(42).includes('CPU：0'));
assert.ok(show(42).includes(time));
assert.ok(!show(42).includes('.234'));
assert.equal(show(40),'周期 40');
assert.equal(show(41.5),'');
api.draw(chart,{series:[],xAxis:{type:'category',data:['a']},dataZoom:[]});
assert.equal(api.instances.get(chart).option.xAxis.type,'category');
assert.equal(api.instances.get(chart).option.tooltip.formatter,undefined);
const duplicate = [point(41),point(42),point(42,{cpu1c:null}),point(43)];
api.draw(chart,{series:run(duplicate)});
assert.equal(api.instances.get(chart).option.tooltip.formatter([{axisValue:42,seriesName:'CPU'}]),'周期 42');
const entry = points => ({name:'CPU',field:'cpu1c',divisor:1,stream:api.overlayStream(points,['cpu1c'])});
const tip = api.overlayTooltip([entry(continuous)],'%',chart);
assert.equal(tip.formatter([{axisValue:42}]).children[1].children[0].children[2].textContent,'0 %');
assert.equal(tip.formatter([{axisValue:40}]).children[1].children.length,0);
assert.equal(api.overlayTooltip([entry(duplicate)],'%',chart).formatter([{axisValue:42}]).children[1].children.length,0);
const c = compactRun(continuous);
const tooltip = c.compact.sampleTooltip([{item:c.process,name:'CPU',color:'red'}],2,'%',chart);
assert.equal(tooltip.formatter([{axisValue:42}]).children[1].children[0].children[2].textContent,'0 %');
assert.ok(tooltip.formatter([{axisValue:42}]).children[0].textContent.endsWith(time+' · 周期 42'));
assert.ok(!tooltip.formatter([{axisValue:42}]).children[0].textContent.includes('.234'));
assert.equal(tooltip.formatter([{axisValue:40}]).children[1].children.length,0);
const d = compactRun(duplicate);
assert.equal(d.compact.sampleTooltip([{item:d.process,name:'CPU'}],2,'%',chart)
  .formatter([{axisValue:42}]).children[1].children.length,0);
const mixed = api.overlayTooltip([entry([point(41)]),entry([point(41,{ts:2345})])],'%',chart)
  .formatter([{axisValue:41}]);
assert.ok(mixed.children[0].textContent.includes('原始时间不唯一'));
assert.equal(mixed.children[1].children.length,2);
assert.ok(mixed.children[1].children.every(row=>row.children[3].textContent.includes('原始时间')));
"""
        self.run_report_script(script)

    def test_compact_full_resolution_samples_and_tooltip(self):
        from perf_report import render_report
        from perf_report_data import build_report_data
        from perf_report_compact import render_document

        sid = self.load(''.join(self.s(t) + (self.p(t, cpu1c=t % 100, rss_kb=1024)
                                            if t != 601 else '') for t in range(1, 722)))
        source = build_report_data(self.store, sid, include_full_system=True)
        default = ReportMarkup(render_report(self.store, sid)).payload()
        # full_points are no longer downsampled; default report keeps all points.
        src_fp = source['systems'][0]['full_points']
        self.assertEqual(default['systems'][0]['full_points'], src_fp)
        data = ReportMarkup(render_report(self.store, sid, style='compact')).payload()
        system, process = data['systems'][0], data['processes'][0]
        self.assertEqual(len(system['chart_samples']), 721)
        self.assertEqual(len(process['chart_samples']), 720)
        self.assertEqual(system['chart_samples'],
                         [[p['cycle'], p['ts'], p['cpu_single_core'], p['mem_used_mb']]
                          for p in source['systems'][0]['full_points']])
        self.assertEqual([r[2] for r in process['chart_samples']],
                         [t % 100 for t in range(1, 722) if t != 601])
        with self.assertRaisesRegex(ValueError, '完整整机采样'):
            render_document(build_report_data(self.store, sid))
        js = (Path(__file__).parent / 'report_assets/report_compact.js').read_text()
        prefix = js[:js.index("  const byId =")]
        harness = """
const assert = require('node:assert/strict');
global.window = {};
class Node {
  constructor() { this.textContent=''; this.style={}; this.children=[]; this.events={}; this.nodes=new Map(); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  setAttribute() {}
  addEventListener(type,callback) { this.events[type]=callback; }
  querySelector(selector) {
    if (!this.nodes.has(selector)) this.nodes.set(selector,new Node());
    return this.nodes.get(selector);
  }
}
const nodes=new Map();
global.document = {
  getElementById(id) {
    if (!nodes.has(id)) { const node=new Node(); node.id=id; node.textContent=JSON.stringify(data); nodes.set(id,node); }
    return nodes.get(id);
  },
  createElement: () => new Node(),
  documentElement:{clientWidth:900,clientHeight:420,classList:{add(){}}}
};
const rows = box => box.children[1].children.map(row => row.children.slice(1).map(n => n.textContent).join('：'));
"""
        shared = Path('report_assets/report.js').read_text(encoding='utf-8')
        shared = shared[shared.index('  const topCycles ='):shared.index('  const observer =')] + shared[
            shared.index('  function exactStats('):shared.index('  // Never derive MB statistics')]
        script = 'const data = ' + json.dumps(data) + ';\n' + harness + shared
        script += '\nwindow.shared = {data,valid,fmt,scaleMetric,metric,exactStats,processLabel,el};\n'
        script += prefix + '\nreturn {curves,cpuTooltip,sampleTooltip}; };\n'
        script += """
const system = window.shared.data.systems[0], process = window.shared.data.processes[0];
const options = new Map();
window.shared.draw = (node, option) => options.set(node.id,option);
const overview = (role, ts) => options.get(system.id+'-'+role).tooltip.formatter([{axisValue:ts}]);
const api = window.setupCompactReport(system,window.shared);
const lines = api.curves(process,'cpu1c','test','red');
assert.equal(lines.flatMap(s => s.data).length,720);
assert.equal(lines.length,2); // Missing cycle must break the curve.
assert.equal(api.curves(system,'mem_used_mb','memory','red').flatMap(s => s.data).length,721);
const chart = {getBoundingClientRect:()=>({left:100,top:100,right:1000})};
const tooltip = api.cpuTooltip([process],chart);
assert.equal(tooltip.backgroundColor,'#ffffffd9');
assert.equal(tooltip.appendToBody,true);
assert.equal(tooltip.confine,false);
assert.equal(tooltip.transitionDuration,0); // Position interpolation can briefly moveoutside the viewport.
assert.equal(tooltip.displayTransition,false); // Hidden shells must not overflow after shrinking the window.
assert.equal(tooltip.enterable,true);
assert.equal(tooltip.hideDelay,1000);
assert.deepEqual(tooltip.position([700,280],[],null,null,{contentSize:[560,390]}),[128,-82]);
assert.deepEqual(tooltip.position([697,280],[],null,null,{contentSize:[560,390]}),[128,-82]); // Entry from the right holds still.
assert.deepEqual(tooltip.position([-200,-200],[],null,null,{contentSize:[560,390]}),[-88,-88]);
const show = ts => tooltip.formatter([{axisValue:ts}]);
assert.equal(tooltip.formatter([]),'');
const missing = system.chart_samples[600];
assert.deepEqual(rows(show(missing[1])),['整机总 CPU：'+window.shared.fmt(missing[2])+' %']);
const present = process.chart_samples[600];
assert.ok(rows(show(present[1])).includes(window.shared.processLabel(process)+'：'+window.shared.fmt(present[2])+' %'));
assert.equal(show(present[1]).className,'compact-tooltip');
assert.equal(show(present[1]).children[1].className,'compact-tooltip-list');
const memory = api.sampleTooltip([
  {item:system,name:'整机内存',color:'#202c40'},
  {item:process,name:process.name,color:'#2e956b',divisor:1024}
],3,'MB',chart);
assert.equal(rows(memory.formatter([{axisValue:present[1]}]))[1],process.name+'：1.00 MB');
assert.deepEqual(rows(memory.formatter([{axisValue:missing[1]}])),['整机内存：'+window.shared.fmt(missing[3])+' MB']);
assert.equal(memory.formatter([{axisValue:present[1]}]).children[1].children[1].children[0].style.backgroundColor,'#2e956b');
const zero = process.chart_samples.find(row=>row[2]===0);
assert.equal(rows(show(zero[1]))[1],window.shared.processLabel(process)+'：0 %');
const assertOverview = sample => {
  assert.deepEqual(rows(overview('system-cpu',sample[1])),['整机总 CPU：'+window.shared.fmt(sample[2])+' %']);
  assert.deepEqual(rows(overview('memory',sample[1])),['整机已用内存：'+window.shared.fmt(sample[3])+' MB']);
  for (const role of ['system-cpu','memory']) {
    assert.equal(overview(role,sample[1]).children[0].textContent,
      (() => { const d=new Date(sample[1]), pad=n=>String(n).padStart(2,'0');
        return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
      })()+' · 周期 '+sample[0]);
  }
};
assertOverview(missing); // Missing process sample does not affect the overview.
assertOverview(system.chart_samples[601]);
process.chart_samples.push([9999,present[1],999,999]);
window.setupCompactReport(system,window.shared);
assertOverview(system.chart_samples[601]); // A process's different cycle is irrelevant here.
const systemOnly=['整机总 CPU：'+window.shared.fmt(system.chart_samples[601][2])+' %'];
const cpuBox=()=>window.setupCompactReport(system,window.shared).cpuTooltip([process])
  .formatter([{axisValue:present[1]}]);
assert.deepEqual(rows(cpuBox()),systemOnly);
assert.ok(!cpuBox().children[0].textContent.includes('周期'));
process.chart_samples.pop();
for (const duplicates of [2,3]) {
  process.chart_samples.push([...present]);
  assert.deepEqual(rows(cpuBox()),systemOnly);
}
process.chart_samples.pop(); process.chart_samples.pop();
const oldCycle=present[0];
present[0]=9999;
assert.equal(rows(cpuBox()).length,2); // Independently valid samples need not share a cycle.
assert.ok(!cpuBox().children[0].textContent.includes('周期'));
present[0]=oldCycle;
const oldCpu=present[2];
for (const invalid of [null,undefined,NaN,Infinity,'2']) {
  present[2]=invalid;
  assert.deepEqual(rows(cpuBox()),systemOnly);
}
present[2]=oldCpu;
assert.deepEqual(rows(api.cpuTooltip([process]).formatter([{axisValue:present[1]+0.5}])),[]);
assertOverview(system.chart_samples[601]);
system.chart_samples.push([...system.chart_samples[601]]);
window.setupCompactReport(system,window.shared);
for (const role of ['system-cpu','memory']) {
  assert.deepEqual(rows(overview(role,present[1])),[]);
  assert.ok(overview(role,present[1]).children[0].textContent.endsWith(' · 周期 '+present[0]));
}
assert.deepEqual(rows(cpuBox()),[window.shared.processLabel(process)+'：'+window.shared.fmt(present[2])+' %']);
system.chart_samples.pop();
system.chart_samples.push([9999,present[1],20,100]);
assert.deepEqual(rows(cpuBox()),[window.shared.processLabel(process)+'：'+window.shared.fmt(present[2])+' %']);
for (const role of ['system-cpu','memory']) {
  assert.deepEqual(rows(overview(role,present[1])),[]);
  assert.ok(!overview(role,present[1]).children[0].textContent.includes('周期'));
}
system.chart_samples.pop();
// Sort converted units, including the reference, without changing entry colors.
const originalSystemSamples=system.chart_samples, originalProcessSamples=process.chart_samples;
system.chart_samples=[[1,1000,2,2]];
process.chart_samples=[[1,1000,4,4096]];
const small={...process,id:process.id+'-small',name:'small',chart_samples:[[1,1000,1,1024]]};
const empty={...process,id:process.id+'-empty',name:'empty',chart_samples:[[1,1000,null,null]]};
const zeroItem={...process,id:process.id+'-zero',name:'zero',chart_samples:[[1,1000,0,0]]};
window.shared.data.processes.push(small,empty,zeroItem);
nodes.delete(system.id);
const rankedApi=window.setupCompactReport(system,window.shared);
const rankedEntries=[
  {item:system,name:'整机',color:'#202c40',divisor:1},
  {item:small,name:'小进程',color:'#111111',divisor:1024},
  {item:process,name:'大进程',color:'#222222',divisor:1024},
  {item:empty,name:'无效',color:'#333333',divisor:1024},
  {item:zeroItem,name:'零进程',color:'#444444',divisor:1024}
];
const ranked=rankedApi.sampleTooltip(rankedEntries,3,'MB',chart).formatter([{axisValue:1000}]);
assert.deepEqual(rows(ranked),['大进程：4.00 MB','整机：2.00 MB','小进程：1.00 MB','零进程：0 MB']);
assert.deepEqual(ranked.children[1].children.map(row=>row.children[0].style.backgroundColor),
  ['#222222','#202c40','#111111','#444444']);
// The legend selection drives both the curves and tooltip; the reference stays selected.
for (const role of ['combined-cpu','combined-memory']) {
  const controls=document.getElementById(system.id).querySelector('[data-role="'+role+'"] .legend-controls');
  const [actions,list]=controls.children;
  const button=label=>actions.children.find(node=>node.textContent===label);
  const chartOption=()=>options.get(system.id+'-'+role);
  const box=()=>chartOption().tooltip.formatter([{axisValue:1000}]);
  const labels=()=>box().children[1].children.map(row=>row.children[1].textContent);
  const systemCheck=list.children[0].children[0];
  assert.equal(systemCheck.checked,true);
  assert.equal(systemCheck.disabled,true);
  assert.equal(button('全隐'),undefined);
  assert.ok(button('仅整机'));
  assert.deepEqual(labels(),[window.shared.processLabel(process),'整机',window.shared.processLabel(small),window.shared.processLabel(zeroItem)]);
  button('仅整机').events.click();
  assert.deepEqual(labels(),['整机']);
  assert.equal(chartOption().series.length,1);
  assert.equal(systemCheck.checked,true);
  assert.ok(list.children.slice(1).every(label=>!label.children[0].checked));
  button('全显').events.click();
  const processLabel=list.children.find(label=>label.children[1].textContent===window.shared.processLabel(process));
  processLabel.children[0].checked=false; processLabel.children[0].events.change();
  assert.ok(!labels().includes(window.shared.processLabel(process)));
  assert.ok(chartOption().series.every(series=>series.name!==window.shared.processLabel(process)));
  assert.ok(labels().includes('整机'));
  button('仅前 15 + 整机').events.click();
  assert.ok(labels().includes(window.shared.processLabel(process)));
  const tooltipRow=box().children[1].children.find(row=>row.children[1].textContent===window.shared.processLabel(process));
  assert.equal(tooltipRow.children[0].style.backgroundColor,processLabel.children[1].style.color);
}
window.shared.data.processes.splice(-3);
system.chart_samples=originalSystemSamples; process.chart_samples=originalProcessSamples;
"""
        self.run_report_script(script)

    def test_compact_report_statistics_security_and_independent_cache(self):
        from unittest.mock import patch
        from perf_report import render_report
        from perf_report_data import build_report_data
        from perf_report_ui import prepare_display
        from perf_report_compact import JS, REPORT_CSP, render_document

        hostile = '</script><img src=x onerror=alert(1)>'
        sid = self.load(self.s(1) + self.p(1, name=hostile, cpu1c=0, rss_kb=1024) +
                        self.s(2) + self.p(2, name=hostile, cpu1c=20, rss_kb=3072))
        source = build_report_data(self.store, sid, include_full_system=True)
        before = json.dumps(source, sort_keys=True)
        from copy import deepcopy
        compact = render_document(deepcopy(source))
        self.assertEqual(json.dumps(source, sort_keys=True), before)
        markup = ReportMarkup(compact)
        data = markup.payload()
        expected = prepare_display(source)
        self.assertEqual(data['systems'][0]['metrics'], expected['systems'][0]['metrics'])
        self.assertEqual(data['systems'][0]['chart_samples'],
                         [[p['cycle'], p['ts'], p['cpu_single_core'], p['mem_used_mb']]
                          for p in source['systems'][0]['full_points']])
        self.assertNotIn('full_points', data['systems'][0])
        self.assertEqual(data['processes'][0]['metrics'], expected['processes'][0]['metrics'])
        self.assertEqual(data['processes'][0]['metrics']['cpu1c']['avg'], 10)
        self.assertEqual(data['processes'][0]['metrics']['rss_kb']['p95'], 3072)
        self.assertNotIn('full_cycles', data['processes'][0])
        self.assertIn('data-sort="2.0"', compact)  # RSS mean is displayed in MB.
        self.assertNotIn(('img', {'src': 'x', 'onerror': 'alert(1)'}), markup.tags)
        self.assertEqual(markup.scripts[-1], [{}, JS])
        digest = base64.b64encode(hashlib.sha256(JS.encode()).digest()).decode()
        self.assertIn("script-src 'sha256-" + digest + "'", REPORT_CSP)
        for attrs, content in markup.scripts[:-1]:
            self.assertEqual(attrs['type'], 'application/json')
            self.assertNotRegex(content, r'[<>&]')
        for tag, attrs in markup.tags:
            self.assertFalse(any(key.startswith('on') for key in attrs))
            self.assertFalse({'src', 'srcdoc', 'srcset'}.intersection(attrs))
        policies = [attrs['content'] for tag, attrs in markup.tags
                    if tag == 'meta' and attrs.get('http-equiv') == 'Content-Security-Policy']
        self.assertEqual(policies, [REPORT_CSP])
        default = render_report(self.store, sid)
        def _strip_sheet_rev(doc):
            import re
            return re.sub(r'<meta name="sheet-rev" content="[^"]*">', '', doc)
        self.assertEqual(_strip_sheet_rev(render_report(self.store, sid, style='compact')), compact)
        self.assertNotEqual(default, compact)
        with patch('perf_report.build_report_data', side_effect=AssertionError('cache miss')):
            self.assertEqual(_strip_sheet_rev(render_report(self.store, sid)), _strip_sheet_rev(default))
            self.assertEqual(_strip_sheet_rev(render_report(Store(self.store.path), sid, style='compact')), compact)
        with self.assertRaises(ValueError):
            render_report(self.store, sid, style='unknown')
        with self.store.connect() as db:
            db.execute("UPDATE report_compact_cache SET document=? WHERE session=?", (b'corrupt', sid))
        self.assertEqual(_strip_sheet_rev(render_report(self.store, sid, style='compact')), compact)
        self.assertTrue(self.store.delete(sid))
        with self.store.connect() as db:
            for table in ('report_cache', 'report_compact_cache'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
        with self.assertRaises(KeyError):
            render_report(self.store, sid, style='compact')

    def test_report_cache_persists_and_is_session_scoped(self):
        from unittest.mock import patch
        from perf_report import render_report

        sid = self.load(self.s(1) + self.p(1))
        report = render_report(self.store, sid)
        reopened = Store(self.store.path)
        with patch("perf_report.build_report_data", side_effect=AssertionError("不得重复分析")), \
                patch("perf_report.render_document", side_effect=AssertionError("不得重复渲染")):
            self.assertEqual(render_report(reopened, sid), report)
            self.store.save_group(sid, self.config(members=[dict(pid=1, name="a")]))
            self.assertEqual(render_report(reopened, sid), report)
        other = self.load(self.s(2) + self.p(2, name="other"))
        self.assertNotEqual(render_report(reopened, other), report)
        self.assertTrue(reopened.delete(sid))
        with self.assertRaises(KeyError):
            render_report(reopened, sid)
        with reopened.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT session FROM report_cache")], [other])

    def test_report_cache_version_and_corruption_rebuild(self):
        from unittest.mock import patch
        from perf_report import build_report_data, render_report

        sid = self.load(self.s(1) + self.p(1))
        report = render_report(self.store, sid)
        with patch("perf_report.REPORT_CACHE_VERSION", "next-version"), \
                patch("perf_report.build_report_data", wraps=build_report_data) as build:
            self.assertEqual(render_report(self.store, sid), report)
            self.assertEqual(render_report(self.store, sid), report)
            self.assertEqual(build.call_count, 1)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT version FROM report_cache").fetchone()[0], "next-version")
                db.execute("UPDATE report_cache SET document=?", (b"broken",))
            self.assertEqual(render_report(self.store, sid), report)
            self.assertEqual(build.call_count, 2)

    def test_report_cache_failure_retries_and_deletion_during_build(self):
        from unittest.mock import patch
        from perf_report import build_report_data, render_report

        sid = self.load(self.s(1) + self.p(1))
        for target in ("build_report_data", "render_document"):
            with patch("perf_report." + target, side_effect=RuntimeError("generation failed")):
                with self.assertRaises(RuntimeError):
                    render_report(self.store, sid)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM report_cache").fetchone()[0], 0)
        self.assert_report(render_report(self.store, sid))
        other = self.load(self.s(2) + self.p(2))

        def build_then_delete(store, session_id, **kwargs):
            data = build_report_data(store, session_id, **kwargs)
            store.delete(session_id)
            return data

        with patch("perf_report.build_report_data", side_effect=build_then_delete):
            with self.assertRaises(KeyError):
                render_report(self.store, other)
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM report_cache WHERE session=?", (other,)).fetchone())

    def test_report_cache_coalesces_concurrent_requests(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from unittest.mock import patch
        from perf_report import build_report_data, render_report

        sid = self.load(self.s(1) + self.p(1))
        reopened = Store(self.store.path)
        barrier = threading.Barrier(2)

        def request(store):
            barrier.wait(timeout=10)
            return render_report(store, sid)

        with patch("perf_report.build_report_data", wraps=build_report_data) as build:
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(request, self.store)
                second = executor.submit(request, reopened)
                self.assertEqual(first.result(timeout=30), second.result(timeout=30))
            self.assertEqual(build.call_count, 1)

    def test_report_all_identities_including_dp_beyond_top_100(self):
        import re
        from unittest.mock import patch
        from perf_report import render_report

        rows = self.s(1) + "".join(self.p(1, pid, f"worker-{pid}") for pid in range(1, 106))
        rows += "DP,1,1,999999,1,worker-1\nDP,1,999,123456,1,dma-only\n"
        sid = self.load(rows)
        with patch.object(self.store, "processes", side_effect=AssertionError("不得使用排行截断")):
            report = render_report(self.store, sid)
        data = self.assert_report(report)
        # DP-only processes (p_records==0) are filtered from the visible list.
        processes = {p["name"]: p for p in data["processes"]}
        self.assertEqual(len(processes), 105)
        self.assertEqual(set(processes), {f"worker-{pid}" for pid in range(1, 106)})
        for pid in range(1, 106):
            self.assertEqual(processes[f"worker-{pid}"]["pids"], [pid])
            self.assertEqual(processes[f"worker-{pid}"]["metrics"]["cpu"]["count"], 1)
        self.assertEqual(processes["worker-1"]["dp_records"], 1)
        self.assertIn("整机 CPU 总占用", report)

    def test_report_exact_identity_and_system_series_reuse(self):
        import re
        from unittest.mock import patch
        from perf_report import render_report

        rows = self.s(100) + self.p(100, cpu=11, rss_kb=101)
        rows += self.p(100, name="renamed", cpu=22, rss_kb=202)
        rows += self.p(100, pid=2, cpu=33, rss_kb=303)
        rows += self.s(1) + self.p(1, cpu=44, rss_kb=404)
        sid = self.load(rows)
        with patch.object(self.store, "report_series", wraps=self.store.report_series) as series:
            report = render_report(self.store, sid)
        data = self.assert_report(report)
        # 合并后同名进程合并：段0和段1的 "a" 合并为一个进程
        self.assertEqual(len(data["processes"]), 2)
        self.assertEqual([s["segment"] for s in data["systems"]], [0, 1])
        self.assertEqual([s["samples"] for s in data["systems"]], [1, 1])
        by_name = {p["name"]: p for p in data["processes"]}
        # "a" 合并了段0(pid=1,cpu=11 + pid=2,cpu=33)和段1(pid=1,cpu=44)
        a = by_name["a"]
        self.assertIsNone(a["segment"])
        self.assertTrue(a["merged_process"])
        self.assertEqual(a["pids"], [1, 2])
        self.assertTrue(a["concurrent"])
        self.assertEqual(len(a["full_cycles"]), 2)
        # 段0(pid1 cpu=11 + pid2 cpu=33)同cycle求和→cpu=44, 段1(pid1 cpu=44)
        # 合并后 metrics 从合并 full_cycles 重算：cpu=[44,44], rss=[404,404]
        self.assert_metric(a["metrics"]["cpu"], 2, [44, 44, 44, 44, 44])
        self.assert_metric(a["metrics"]["rss_kb"], 2, [404, 404, 404, 404, 404])
        # "renamed" 单段进程，仍转为 merged_process=True（cycle 已偏移）
        renamed = by_name["renamed"]
        self.assertIsNone(renamed["segment"])
        self.assertTrue(renamed["merged_process"])
        self.assertEqual(renamed["pids"], [1])
        self.assertFalse(renamed["concurrent"])
        self.assertEqual(len(renamed["full_cycles"]), 1)
        self.assert_metric(renamed["metrics"]["cpu"], 1, [22] * 5)
        self.assert_metric(renamed["metrics"]["rss_kb"], 1, [202] * 5)
        # 完整载荷一次生成；不再按PID调用旧采样接口。
        series.assert_not_called()

    def test_report_zero_null_and_actual_cpu_plot_coordinates(self):
        from perf_report import render_report

        rows = self.s(1).replace(",7,1,", ",7,40,") + self.p(1, cpu=20, cpu1c=960, rss_kb=0)
        rows += self.s(2).replace(",7,1,", ",7,40,") + self.p(2, cpu=0, cpu1c=800, rss_kb=0)
        rows += self.s(3).replace(",7,1,", ",7,40,") + self.p(3, cpu=999, rss_kb=999)
        sid = self.load(rows)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.cpu1c',NULL,'$.rss_kb',NULL) "
                       "WHERE session=? AND kind='P' AND ts=3", (sid,))
        data = self.assert_report(render_report(self.store, sid))
        process = data["processes"][0]
        self.assert_metric(process["metrics"]["cpu"], 3, [0, 339.67, 999, 999, 999])
        self.assert_metric(process["metrics"]["cpu1c"], 2, [800, 880, 960, 960, 960])
        self.assert_metric(process["metrics"]["rss_kb"], 2, [0] * 5)
        self.assertEqual([row[2:4] for row in process["full_cycles"]],
                         [[20, 960], [0, 800], [999, None]])
        self.assertEqual(process["active"]["cycles"], 2)
        pts = [dict(zip(data["full_cycle_schema"], row), segment=0)
               for row in process["full_cycles"]]
        cpu = self.report_lines(pts, "cpu1c", mark_runs=True)
        rss = self.report_lines(pts, "rss_kb", 1024, mark_runs=True)
        system = self.report_lines(data["systems"][0]["series"]["points"], "cpu_single_core")
        self.assertEqual(cpu, [[[1, 960], [2, 800]]])
        self.assertEqual(rss, [[[1, 0], [2, 0]]])
        self.assertEqual(system, [[[1, 320], [2, 320], [3, 320]]])
        self.assert_lines(cpu, 2, 1)
        self.assert_lines(rss, 2, 1)
        self.assert_lines(system, 3, 2)

    def test_report_series_metric_gaps_and_cycle_boundaries(self):
        # (assignment, ts, cpu_edges, rss_edges, cpu_edges_marked, rss_edges_marked)
        # Cycle gaps split lines in both Python marked_rows and JS markRuns.
        mutations = {
            "cpu_null": ("data=json_set(data,'$.cpu',NULL)", 3, 3, 5, 3, 5),
            "rss_null": ("data=json_set(data,'$.rss_kb',NULL)", 3, 5, 3, 5, 3),
            "missing_cycle": ("cycle=30", 3, 3, 3, 3, 3),
            "duplicate_cycle": ("cycle=2", 3, 3, 3, 3, 3),
            "equal_time": ("data=json_set(data,'$.ts',2)", 3, 4, 4, 4, 4),
            "backward_time": ("data=json_set(data,'$.ts',1)", 3, 4, 4, 4, 4),
        }
        for case, (assignment, ts, cpu_edges, rss_edges, cpu_marked, rss_marked) in mutations.items():
            with self.subTest(case=case):
                sid = self.load("".join(self.s(i) + self.p(i, name=case, cpu=i, cpu1c=i, rss_kb=i)
                                       for i in range(1, 7)))
                with self.store.connect() as db:
                    db.execute("UPDATE records SET " + assignment +
                               " WHERE session=? AND kind='P' AND ts=?", (sid, ts))
                series = self.store.report_series(sid, "P", 0, pid=1, name=case)
                self.assertFalse(series["sampled"])
                self.assertEqual(series["total"], 6)
                points = series["points"]
                for field, expected, expected_marked in (("cpu", cpu_edges, cpu_marked), ("rss_kb", rss_edges, rss_marked)):
                    count = 5 if case == field.replace("rss_kb", "rss") + "_null" else 6
                    self.assert_lines(self.report_lines(points, field), count, expected)
                    self.assert_lines(self.report_lines(points, field, mark_runs=True), count, expected_marked)
                if case in ("cpu_null", "rss_null"):
                    broken = "cpu" if case == "cpu_null" else "rss_kb"
                    intact = "rss_kb" if broken == "cpu" else "cpu"
                    self.assertNotEqual(points[1]["_run_" + broken], points[3]["_run_" + broken])
                    self.assertEqual(points[1]["_run_" + intact], points[3]["_run_" + intact])

    def test_report_downsampling_preserves_hidden_gaps_not_artificial_gaps(self):
        from perf_report import render_report

        sid = self.load("".join(self.s(i) + self.p(i, cpu=i, cpu1c=i, rss_kb=i) for i in range(1, 3002)))
        continuous = self.store.report_series(sid, "P", 0, pid=1, name="a", limit=4)
        self.assertTrue(continuous["sampled"])
        self.assertEqual(continuous["total"], 3001)
        self.assertGreaterEqual(len(continuous["points"]), 2)
        self.assertLessEqual(len(continuous["points"]), 4)
        self.assertTrue(any(b["cycle"] > a["cycle"] + 1
                            for a, b in zip(continuous["points"], continuous["points"][1:])))
        self.assert_lines(self.report_lines(continuous["points"], "cpu"),
                          len(continuous["points"]), len(continuous["points"]) - 1)
        full_report = render_report(self.store, sid)
        full_data = self.assert_report(full_report)
        # full_cycles are no longer downsampled; all rows are kept.
        self.assertEqual(len(full_data["processes"][0]["full_cycles"]), 3001)
        self.assertNotIn("full_cycles_downsampled", full_data["processes"][0])
        self.assert_metric(full_data["processes"][0]["metrics"]["cpu1c"],
                           3001, [1, 1501, 2851, 2971, 3001])
        # series.points is dropped for processes with full_cycles (redundant).
        self.assertNotIn("points", full_data["processes"][0].get("series", {}))
        raw_points = [dict(zip(full_data["full_cycle_schema"], row), segment=0)
                      for row in full_data["processes"][0]["full_cycles"]]
        self.assert_lines(self.report_lines(raw_points, "cpu1c", mark_runs=True), len(raw_points), len(raw_points) - 1)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.cpu',NULL,'$.cpu1c',NULL) "
                       "WHERE session=? AND kind='P' AND ts=501", (sid,))
            db.execute("UPDATE records SET data=json_set(data,'$.cpu_total',NULL) "
                       "WHERE session=? AND kind='S' AND ts=501", (sid,))
            # This test deliberately edits an already analyzed source snapshot.
            for t in ("report_cache", "report_data_cache"):
                db.execute(f"DELETE FROM {t} WHERE session=?", (sid,))
        gapped = self.store.report_series(sid, "P", 0, pid=1, name="a", limit=4)
        points = gapped["points"]
        self.assertTrue(all(point["cpu"] is not None for point in points))
        self.assertLess(points[0]["ts"], 501)
        self.assertGreater(points[-1]["ts"], 501)
        self.assertNotEqual(points[0]["_run_cpu"], points[-1]["_run_cpu"])
        self.assertEqual(points[0]["_run_rss_kb"], points[-1]["_run_rss_kb"])
        for field, count in (("cpu", len(points) - 2), ("rss_kb", len(points) - 1)):
            self.assert_lines(self.report_lines(points, field), len(points), count)
        system = self.store.report_series(sid, "S", 0, limit=4)
        self.assertNotEqual(system["points"][0]["_run_cpu_total"],
                            system["points"][-1]["_run_cpu_total"])
        report = render_report(self.store, sid)
        data = self.assert_report(report)
        process = data["processes"][0]
        self.assertEqual(len(process["full_cycles"]), 3001)
        self.assert_metric(process["metrics"]["cpu1c"], 3000, [1, 1501.33, 2851, 2971, 3001])
        self.assert_metric(process["metrics"]["rss_kb"], 3001, [1, 1501, 2851, 2971, 3001])
        # The null gap at ts=501 may or may not survive uniform downsampling.
        # series.points is dropped; system series still has points.
        sys_series = data["systems"][0]["series"]
        self.assertTrue(sys_series["sampled"])
        self.assertEqual(sys_series["total"], 3001)
        self.assertLessEqual(len(sys_series["points"]), 600)
        self.assertNotIn(501, [p["ts"] for p in sys_series["points"]], "真实null缺口应隐藏在采样点之间")
        valid = [p for p in sys_series["points"] if p["cpu_total"] is not None]
        self.assertGreater(len(valid), 2)
        self.assertLess(valid[0]["ts"], 501)
        self.assertGreater(valid[-1]["ts"], 501)
        self.assertNotEqual(valid[0]["_run_cpu_total"], valid[-1]["_run_cpu_total"])
        # 选择真实缺口两侧相邻采样点；即使null没有入选也不能连线。
        left = max((p for p in valid if p["ts"] < 501), key=lambda p: p["ts"])
        right = min((p for p in valid if p["ts"] > 501), key=lambda p: p["ts"])
        self.assertNotEqual(left["_run_cpu_total"], right["_run_cpu_total"])
        groups = self.report_lines(sys_series["points"], "cpu_total")
        self.assert_lines(groups, len(valid), len(valid) - 2)
        self.assertTrue(all(not (g[0][0] < 501 < g[-1][0]) for g in groups))
        raw_points = [dict(zip(data["full_cycle_schema"], row), segment=0)
                      for row in process["full_cycles"]]
        valid_raw = [p for p in raw_points if p["cpu1c"] is not None]
        raw_lines = self.report_lines(raw_points, "cpu1c", mark_runs=True)
        # The null gap at ts=501 may survive downsampling and break the line once.
        null_survives = any(p.get("ts") == 501 and p.get("cpu1c") is None for p in raw_points)
        expected_edges = len(valid_raw) - (2 if null_survives else 1)
        self.assert_lines(raw_lines, len(valid_raw), expected_edges)

    def test_report_low_value_process_drops_full_cycles(self):
        from perf_report import render_report

        # Process "idle" has cpu1c=0 everywhere (P95=0, active_cycles=0).
        # Process "busy" has cpu1c>0 (P95>0, active cycles plenty).
        lines = []
        for i in range(1, 51):
            lines.append(self.s(i))
            lines.append(self.p(i, pid=1, name="busy", cpu1c=i % 10 + 1, rss_kb=100))
            lines.append(self.p(i, pid=2, name="idle", cpu1c=0, rss_kb=50))
        sid = self.load("".join(lines))
        report = render_report(self.store, sid)
        data = self.assert_report(report)
        by_name = {p["name"]: p for p in data["processes"]}
        # Low-value process: full_cycles dropped, series.points kept.
        idle = by_name["idle"]
        self.assertEqual(idle["full_cycles"], [])
        self.assertTrue(idle.get("full_cycles_dropped"))
        self.assertIn("points", idle["series"])
        # Statistics are intact.
        self.assertEqual(idle["metrics"]["cpu1c"]["p95"], 0)
        self.assertEqual(idle["metrics"]["cpu1c"]["count"], 50)
        self.assertEqual(idle["active"]["cycles"], 0)
        # High-value process: full_cycles kept, series.points dropped.
        busy = by_name["busy"]
        self.assertGreater(len(busy["full_cycles"]), 0)
        self.assertNotIn("points", busy.get("series", {}))
        self.assertFalse(busy.get("full_cycles_dropped"))

    def test_report_low_value_process_with_few_active_cycles_kept(self):
        from perf_report import render_report

        # A process with P95=0 but >10 active cycles should keep full_cycles.
        lines = []
        for i in range(1, 301):
            lines.append(self.s(i))
            # 14 active cycles out of 300 → P95 rank=(95*300+99)//100=285; sorted 286 zeros + 14 ones → value 0.
            lines.append(self.p(i, pid=1, name="sparse", cpu1c=1 if i <= 14 else 0, rss_kb=100))
        sid = self.load("".join(lines))
        report = render_report(self.store, sid)
        data = self.assert_report(report)
        proc = data["processes"][0]
        # P95=0 but active_cycles=14 > LOW_VALUE_ACTIVE_CYCLES(10) → keep full_cycles.
        self.assertEqual(proc["metrics"]["cpu1c"]["p95"], 0)
        self.assertEqual(proc["active"]["cycles"], 14)
        self.assertGreater(len(proc["full_cycles"]), 0)
        self.assertFalse(proc.get("full_cycles_dropped"))

    def test_report_chart_requires_same_segment_known_run_and_increasing_time(self):
        first = dict(ts=1, cpu1c=10, segment=0, _run_cpu1c=1)
        cases = [(dict(ts=1000000, segment=0, _run_cpu1c=1), 1),
                 (dict(ts=2, segment=1, _run_cpu1c=1), 0),
                 (dict(ts=2, segment=0, _run_cpu1c=2), 0),
                 (dict(ts=2, segment=0, _run_cpu1c=None), 0),
                 (dict(ts=1, segment=0, _run_cpu1c=1), 0),
                 (dict(ts=0, segment=0, _run_cpu1c=1), 0)]
        for changes, expected in cases:
            with self.subTest(changes=changes):
                self.assert_lines(self.report_lines([first, dict(first, **changes)], "cpu1c"), 2, expected)
        for invalid in (None, "1"):
            with self.subTest(invalid=invalid):
                self.assert_lines(self.report_lines([first, dict(first, ts=invalid)], "cpu1c"), 1, 0)
                self.assert_lines(self.report_lines([first, dict(first, ts=2, cpu1c=invalid)], "cpu1c"), 1, 0)

    def test_report_offline_markup_and_untrusted_text(self):
        from html import escape
        from html.parser import HTMLParser
        from perf_report import render_report

        payload = '</summary><script>alert("x")</script><img src="https://example.invalid/x" onerror="alert(1)">&'
        sid = self.load(self.p(1, name=payload))
        with self.store.connect() as db:
            db.execute("UPDATE sessions SET name=? WHERE id=?", (payload, sid))
        report = render_report(self.store, sid)
        self.assertNotIn(payload, report)
        self.assertGreaterEqual(report.count(escape(payload, quote=True)), 3)
        data = self.assert_report(report)
        self.assertEqual(data["session"]["name"], payload)
        self.assertEqual(data["processes"][0]["name"], payload)
        self.assertEqual(len(ReportMarkup(report).processes), 1)
        self.assertIn('data-chart="system-cpu"', report)

    def test_report_only_dp_without_system_does_not_fabricate_samples(self):
        from perf_report import render_report

        sid = self.load("DP,1,8,1024,1,dma\n")
        report = render_report(self.store, sid)
        data = self.assert_report(report)
        # DP-only processes (p_records==0) are filtered from the visible list.
        self.assertEqual(len(data["processes"]), 0)
        self.assertEqual(data["systems"][0]["samples"], 0)
        self.assertEqual(data["systems"][0]["series"]["points"], [])
        self.assertEqual(self.report_lines(data["systems"][0]["series"]["points"], "cpu_total"), [])
        for metric in data["systems"][0]["metrics"].values():
            self.assert_metric(metric, 0, [None] * 5)

    def test_report_merged_cycles_reject_duplicate_and_dp_missing_members(self):
        from perf_report import render_report

        fields = ["cpu", "cpu1c", "rss_kb", "rd_kb", "wr_kb", "rchar_kb", "wchar_kb"]
        def member(ts, pid, value):
            return self.p(ts, pid, **dict.fromkeys(fields, value))

        rows = self.s(100) + member(100, 1, 2) + member(100, 2, 3)
        rows += "DP,100,1,999999,1,a\n"  # 同一成员的DP不是额外数值来源。
        rows += self.s(101) + member(101, 1, 10) * 2 + member(101, 2, 20)
        rows += self.s(102) + member(102, 1, 10) + "DP,102,2,999999,1,a\n"
        rows += self.s(103) + member(103, 1, 0) + self.s(104)
        rows += self.s(1) + member(1, 1, 9)  # 回拨开启新段，渲染层合并同名进程。
        data = self.assert_report(render_report(self.store, self.load(rows)))
        # 合并后两段 "a" 合为一个进程
        self.assertEqual(len(data["processes"]), 1)
        process = data["processes"][0]
        self.assertIsNone(process["segment"])
        self.assertTrue(process["merged_process"])
        cycles = [dict(zip(data["full_cycle_schema"], row)) for row in process["full_cycles"]]
        # 段0的4条 + 段1的1条（cycle 偏移后），按 cycle 排序
        self.assertEqual(len(cycles), 5)
        self.assertEqual([c["pids"] for c in cycles], [[1, 2], [1, 2], [1, 2], [1], [1]])
        self.assertEqual([c["p_records"] for c in cycles], [2, 3, 1, 1, 1])
        self.assertEqual((process["p_records"], process["dp_records"]), (8, 2))
        self.assertEqual((process["concurrent_cycles"], process["max_concurrent_pids"]), (3, 2))
        self.assertEqual([p["pids"] for p in process["pid_path"]], [[1, 2], [1], [1]])
        self.assertEqual(process["pid_changes"], 2)
        coverage = process["coverage"]
        for key, value in dict(cycles=6, observed_cycles=5, p_cycles=5,
                               missing_cycles=1, missing_p_cycles=1, duplicate_cycles=1,
                               complete_cycles=3, observed_percent=83.33, complete_percent=50).items():
            self.assertEqual(coverage[key], value, key)
        self.assertEqual(process["active"]["cycles"], 2)
        self.assertEqual(process["active"]["percent_of_segment"], 33.33)
        for field in fields:
            with self.subTest(field=field):
                # 段0: [5, None, None, 0] + 段1: [9] → 合并排序后
                self.assertEqual([c[field] for c in cycles], [5, None, None, 0, 9])
                # 有效值 [0, 5, 9]，count=3, min=0, avg=4.67, p95=9, p99=9, max=9
                self.assert_metric(process["metrics"][field], 3, [0, 4.67, 9, 9, 9])

    def test_report_views_use_only_measured_values_without_zero_filling(self):
        from perf_report import render_report
        from perf_report_data import REQUIRED_PROCESSES
        from perf_report_ui import PROCESS_HEADERS, process_row, required_table

        target = REQUIRED_PROCESSES[-1]["name"]
        text = ""
        for ts in range(1, 25):
            text += self.s(ts)
            text += self.p(ts, 2, "steady", cpu1c=10, rss_kb=2048)
            text += self.p(ts, 3, "zero", cpu1c=0, rss_kb=0)
            if ts <= 22:
                text += self.p(ts, 1, target, cpu1c=105 if ts == 21 else 0, rss_kb=1024)
            if ts == 24:
                text += f"DP,{ts},1,100,1,{target}\n"
        sid = self.load(text)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.cpu1c',NULL) "
                       "WHERE session=? AND kind='P' AND pid=1 "
                       "AND json_extract(data,'$.ts')=22", (sid,))
        html = render_report(self.store, sid)
        data = self.assert_report(html)
        compact = ReportMarkup(render_report(self.store, sid, style="compact")).payload()
        lookup = {p["name"]: p for p in data["processes"]}
        process = lookup[target]
        self.assert_metric(process["metrics"]["cpu1c"], 21, [0, 5, 0, 105, 105])
        self.assert_metric(process["display_metrics"]["rss_mb"], 22, [1] * 5)
        self.assert_metric(lookup["zero"]["metrics"]["cpu1c"], 24, [0] * 5)
        self.assertEqual(process["active"]["metrics"]["cpu1c"]["avg"], 105)
        for p in compact["processes"]:
            self.assertEqual(p["metrics"], lookup[p["name"]]["metrics"])
            self.assertEqual(p["display_metrics"], lookup[p["name"]]["display_metrics"])
        cells = dict(zip(PROCESS_HEADERS, process_row(process, 1)))
        self.assertEqual([cells[h] for h in ("CPU有效周期", "CPU均值 %", "CPU P95 %", "CPU峰值 %")],
                         [21, 5, 0, 105])
        focus = required_table(dict(data, required=[data["required"][-1]]), 0)
        measured = focus.split('class="measured"', 1)[1]
        sorts = [a["data-sort"] for tag, a in ReportMarkup(measured).tags
                 if tag == "td" and "data-sort" in a]
        self.assertEqual([float(v) for v in sorts[:5]], [0, 0, 105, 30.19, 1])
        # target process: P95=0, active_cycles=1 → low-value, full_cycles dropped.
        self.assertTrue(process.get("full_cycles_dropped"))
        self.assertEqual(process["full_cycles"], [])
        self.assertIn('data-chart="cpu-top"', html)
        self.assertNotIn('data-chart="active-top"', html)
        self._check_measured_report_javascript(data, compact, target)

    def _check_measured_report_javascript(self, data, compact, target):
        source = Path("report_assets/report.js").read_text(encoding="utf-8")
        helpers = source[:source.index("  const observer =")]
        functions = source[source.index("  function rank("):source.index("  function mergeTable(")]
        script = "const input = " + json.dumps(dict(data=data, compact=compact, target=target)) + ";\n"
        script += """
const assert = require('node:assert/strict');
global.document = {
  getElementById: () => ({textContent:JSON.stringify(input.data)}),
  documentElement: {classList:{add(){}}}
};
""" + helpers + functions + """
const keys = ['count','min','avg','p95','p99','max','total'];
const compare = (actual, expected) => {
  for (const key of keys) assert.equal(actual[key], expected[key], key);
};
for (const p of data.processes) {
  const expected= structuredClone(p);
  prepareMetrics(p);
  for (const f of fields) compare(p.metrics[f], expected.metrics[f]);
  if (p.full_cycles_dropped) continue;  // low-value: no full_cycles for mergeFull
  const merged = mergeFull(data.systems[0], [p]);
  for (const f of fields) compare(merged.metrics[f], p.metrics[f]);
  compare(merged.metrics.rss_mb, p.display_metrics.rss_mb);
}
for (const p of input.compact.processes) {
  const expected = structuredClone(p.metrics.cpu1c);
  prepareMetrics(p);
  compare(p.metrics.cpu1c, expected);
}
const p = data.processes.find(p => p.name === input.target);
const steady = data.processes.find(p => p.name === 'steady');
assert.deepEqual(rank(data.processes,'cpu1c','avg').map(p => p.name), ['steady',input.target,'zero']);
// target is low-value (full_cycles dropped); mergeFull should reject it.
assert.throws(() => mergeFull(data.systems[0], [p,steady]), /详细采样已省略/);
const merged = mergeFull(data.systems[0], [steady]);
assert.equal(merged.metrics.cpu1c.count,24);
assert.equal(merged.metrics.cpu1c.avg,10);
assert.equal(merged.metrics.cpu1c.p95,10);
assert.equal(merged.metrics.rss_mb.count,24);
assert.equal(merged.metrics.rss_mb.avg,2);
compare(exactStats([{cpu1c:null},{}], 'cpu1c'),
  {count:0,min:null,avg:null,p95:null,p99:null,max:null,total:null});
})();
"""
        self.run_report_script(script)

    def test_report_merged_fields_are_independently_nullable(self):
        from perf_report import render_report

        fields = ["cpu", "cpu1c", "rss_kb", "rd_kb", "wr_kb", "rchar_kb", "wchar_kb"]
        for missing in fields:
            with self.subTest(missing=missing):
                rows = self.s(1) + self.p(1, 1, missing, **dict.fromkeys(fields, 2))
                rows += self.p(1, 2, missing, **dict.fromkeys(fields, 3))
                rows += self.s(2) + self.p(2, 1, missing, **dict.fromkeys(fields, 0))
                sid = self.load(rows)
                with self.store.connect() as db:
                    db.execute("UPDATE records SET data=json_set(data,?,NULL) "
                               "WHERE session=? AND kind='P' AND pid=2", ("$." + missing, sid))
                data = self.assert_report(render_report(self.store, sid))
                self.assertEqual(len(data["processes"]), 1)
                process = data["processes"][0]
                self.assertEqual(process["coverage"]["complete_cycles"], 1)
                self.assertEqual(process["coverage"]["duplicate_cycles"], 0)
                self.assertEqual(process["active"]["cycles"], int(missing != "cpu1c"))
                # When cpu1c is the missing field, P95=0 and active_cycles=0 makes
                # this a low-value process — full_cycles is dropped for payload size.
                if process.get("full_cycles_dropped"):
                    self.assertEqual(process["full_cycles"], [])
                    self.assertIn("points", process["series"])
                    continue
                cycle = dict(zip(data["full_cycle_schema"], process["full_cycles"][0]))
                for field in fields:
                    absent = field == missing
                    self.assertEqual(cycle[field], None if absent else 5)
                    self.assert_metric(process["metrics"][field], 1 if absent else 2,
                                       [0] * 5 if absent else [0, 2.5, 5, 5, 5])
                    self.assertEqual(process["coverage"]["metrics"][field],
                                     dict(valid_cycles=1 if absent else 2, percent=50 if absent else 100))
                    active = missing != "cpu1c" and not absent
                    self.assert_metric(process["active"]["metrics"][field], int(active),
                                       [5] * 5 if active else [None] * 5)

    def test_focus_table_group_interactions(self):
        source = (Path(__file__).parent / "report_assets/report.js").read_text(encoding="utf-8")
        helpers = source[:source.index("  const observer =")]
        functions = source[source.index("  function setupFocusTable("):source.index("  function setupSegment(")]
        script = r"""
const assert = require('node:assert/strict');
class Node {
  constructor() { this.children=[]; this.dataset={}; this.events={}; this.attrs={}; this.hidden=false;
    this.classList={contains: name=>this.className===name,add(){}}; }
  querySelector(selector) { return this.children.find(n=>'.'+n.className===selector) || null; }
  querySelectorAll(selector) {
    if (selector==='td[data-sort]') return this.children.filter(n=>'sort' in n.dataset);
    throw new Error('Unsupported selector: '+selector);
  }
  closest(selector) { assert.equal(selector,'tbody'); return this.parent; }
  get cellIndex() { return this.parent.children.indexOf(this); }
  get childNodes() { return this.children; }
  get textContent() { return this.text || this.children.map(n=>n.textContent).join(''); }
  set textContent(value) { this.text=value; this.children=[]; }
  append(...nodes) { for (const n of nodes) { n.detach(); n.parent=this; this.children.push(n); } }
  prepend(n) { n.detach(); n.parent=this; this.children.unshift(n); }
  detach() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this),1); }
  addEventListener(type, fn) { this.events[type]=fn; }
  setAttribute(k,v) { this.attrs[k]=v; }
  removeAttribute(k) { delete this.attrs[k]; }
}
const makeNode = () => new Node();
global.document = {createElement:makeNode,documentElement:new Node(),getElementById:()=>({textContent:JSON.stringify({
  process_fields:[],full_cycle_schema:[],cycle_axis_schema:[],processes:[
    {id:'p1',pids:[123],metrics:{cpu1c:{p95:10,max:10}}},
    {id:'p2',pids:[123],metrics:{cpu1c:{p95:0,max:0}}}
  ]
})})};
""" + helpers + r"""
function group(name, value, id) {
  const g=el(), identity=el(), strong=el(), measured=el(), standards=[el(),el()];
  measured.className='measured';
  strong.text=name; identity.append(strong); identity.rowSpan=3;
  standards[0].append(identity); g.append(...standards, measured);
  g.dataset.search=name+' module PID123';
  if (id) measured.dataset.process=id;
  const cells=Array.from({length:7},()=>{const c=el();c.dataset.sort=value;return c;});
  measured.append(...cells);
  g.querySelector=s=>s==='.focus-identity'?identity:s==='.measured'?measured:strong;
  g.querySelectorAll=s=>s==='.standard'?standards:cells;
  return g;
}
const table=el(), head=el(), headers=Array.from({length:9},(_,i)=>{
  const h=el(), text=el(), br=el();text.text='column'+i;h.append(text,br);return h;
});
head.rows=[{cells:headers}]; head.querySelectorAll=()=>headers;table.tHead=head;
const a=group('alpha','10','p1'), b=group('beta','0','p2'), c=group('gamma','','');
table.append(a,b,c);table.tBodies=[a,b,c];
const input=el(), standards=el(), count=el(), scroll=el(), wrap=el();
input.value='';standards.checked=true;wrap.dataset.table='excel';
wrap.querySelector=s=>({table,'.table-search':input,'.show-standards':standards,
                      '.table-count':count,'.scroll':scroll}[s]);
wrap.querySelectorAll=s=> {
  if (s==='thead tr:first-child th') return headers;
  const rows=[a,b,c].map(g=>g.querySelector('.measured'));
  if (s==='tr[data-process]') return rows.filter(r=>r.dataset.process);
  if (s==='td[data-sort]') return rows.flatMap(r=>r.querySelectorAll(s));
  throw new Error('Unsupported selector: '+s);
};
const selected=new Set();
""" + functions + r"""
setupTable(wrap,id=>{selected.has(id)?selected.delete(id):selected.add(id);});
assert.equal(count.textContent,'3 / 3 个进程');
assert.equal(headers[1].children.length,2);
assert.equal(headers[2].children[0].children.length,2);
a.querySelector('.measured').events.click();assert.ok(selected.has('p1'));
input.value=' BETA ';scroll.scrollTop=200;input.events.input();
assert.ok(a.hidden && !b.hidden && c.hidden);assert.equal(scroll.scrollTop,0);
assert.equal(count.textContent,'1 / 3 个进程');
for (const checked of [false,true,false,true,false]) {
  standards.checked=checked;standards.events.change();
  for (const g of [a,b,c]) {
    const identity=g.querySelector('.focus-identity'), rows=g.querySelectorAll('.standard');
    assert.equal(identity.rowSpan,checked?3:1);
    assert.equal(identity.parent,checked?rows[0]:g.querySelector('.measured'));
    assert.equal(identity.parent.children[0],identity);
    assert.ok(rows.every(r=>r.hidden===!checked));
    assert.equal(g.querySelectorAll('.measured td[data-sort]').length,7);
  }
  assert.ok(a.hidden && !b.hidden && c.hidden);assert.ok(selected.has('p1'));
}
headers[2].children[0].events.click();assert.deepEqual(table.children,[b,a,c]);
assert.equal(headers[2].attrs['aria-sort'],'ascending');
headers[2].children[0].events.click();assert.deepEqual(table.children,[a,b,c]);
assert.equal(headers[2].attrs['aria-sort'],'descending');
headers[0].children[0].events.click();assert.deepEqual(table.children,[a,b,c]);
assert.equal(headers[2].attrs['aria-sort'],undefined);
assert.equal(c.querySelector('.measured').events.click,undefined);
input.value='no match';input.events.input();assert.equal(count.textContent,'0 / 3 个进程');
input.value='pid123';input.events.input();assert.equal(count.textContent,'3 / 3 个进程');
let prevented=0;
for (const key of ['Enter',' ']) a.querySelector('.measured').events.keydown({key,preventDefault(){prevented++;}});
assert.equal(prevented,2);assert.ok(selected.has('p1'));
assert.equal(a.querySelector('.measured').children[1].textContent,'10.00');
assert.equal(a.querySelector('.focus-identity').querySelector('.process-pid').textContent,'123');
})();
"""
        self.run_report_script(script)

    def test_focus_table_metrics_segments_and_escaping(self):
        import copy
        from perf_report_ui import required_table

        name = 'unsafe "<& process'
        data = dict(required=[dict(name=name, module="module", business="business", excel_row=7,
                                  segments=[dict(segment=0, status="collected", process_ids=["p0"]),
                                            dict(segment=1, status="missing", process_ids=[])])],
                    processes=[dict(id="p0", pids=[123], metrics=dict(
                        cpu1c=dict(p95=100, max=200), rss_kb=dict(max=2048)),
                                    display_metrics=dict(rss_mb=dict(max=2)))])
        original = copy.deepcopy(data)
        html = required_table(data, 0)
        measured = re.search(r'<tr class="measured".*?</tr>', html)[0]
        values = re.findall(r'<td data-sort="([^"]*)"[^>]*>', measured)
        self.assertEqual([float(v) for v in values[:5]], [100, 28.75, 200, 57.5, 2])
        self.assertEqual(values[5:], ["", ""])
        self.assertIn('data-process="p0"', measured)
        self.assertNotIn(name, html)
        self.assertIn('unsafe &quot;&lt;&amp; process', html)
        later = required_table(data, 1)
        self.assertNotIn('data-process=', later)
        measured = re.search(r'<tr class="measured".*?</tr>', later)[0]
        self.assertEqual(re.findall(r'<td data-sort="([^"]*)"[^>]*>', measured), [""] * 7)
        self.assertEqual(data, original)
        data["processes"][0]["metrics"]["cpu1c"] = dict(p95=0, max=0)
        measured = re.search(r'<tr class="measured".*?</tr>', required_table(data, 0))[0]
        self.assertEqual([float(v) for v in re.findall(r'<td data-sort="([^"]*)"[^>]*>', measured)[:4]],
                         [0, 0, 0, 0])

    def test_focus_table_physical_io_cycle_peaks(self):
        from perf_report_ui import number, required_table

        data = dict(required=[dict(name="com.auto.beardrive", module="应用服务", business="车控初始化服务", excel_row=7,
                                   budgets=dict(D="N", E="Y", F=2, G=0.6, H=2, I=0.6, J=150, K=0.2, L=0.3,
                                                M="—", N="—", O="—", P="—", Q="—", R="—", S="—"),
                                   segments=[dict(segment=0, status="collected", process_ids=["p0"])])],
                    processes=[dict(id="p0", pids=[123], metrics=dict(
                        rd_kb=dict(avg=512, p95=1024, max=2048, sum=8192),
                        wr_kb=dict(avg=1024, p95=2048, max=4096, sum=16384),
                        rchar_kb=dict(max=32768), wchar_kb=dict(max=65536)))])
        html = required_table(data, 0)
        self.assertIn("物理 IO 读<br>实测峰值<br>标准 MB/s", html)
        self.assertIn("物理 IO 写<br>实测峰值<br>标准 MB/s", html)
        rows = re.findall(r'<tr\b.*?</tr>', html)[-3:]
        from perf_metrics import round_metric
        source = data["required"][0]["budgets"]
        for row, columns in zip(rows[:2], ("KL", "RS")):
            values = re.findall(r'<td data-sort="([^"]*)">([^<]*)</td>', row)[-2:]
            expected_pairs = []
            for c in columns:
                v = source.get(c)
                if isinstance(v, (int, float)):
                    v = round_metric(v)
                expected_pairs.append(("0" if v == 0 else ("" if v is None else str(v)), number(v)))
            self.assertEqual(values, expected_pairs)
        for read, write, expected in ((2048, 4096, ["2.0", "4.0"]),
                                      (0, 0, ["0", "0"]),
                                      (0.01, 1536, ["0", "1.5"]),
                                      (None, 4096, ["", "4.0"]),
                                      (2048, None, ["2.0", ""])):
            with self.subTest(read=read, write=write):
                metrics = data["processes"][0]["metrics"]
                metrics["rd_kb"]["max"] = read
                metrics["wr_kb"]["max"] = write
                measured = re.search(r'<tr class="measured".*?</tr>', required_table(data, 0))[0]
                cells = [attrs for tag, attrs in ReportMarkup(measured).tags if tag == "td"][-2:]
                self.assertEqual([cell["data-sort"] for cell in cells], expected)
                self.assertEqual([cell["data-io-unit"] for cell in cells], ["cycle", "cycle"])
                self.assertEqual([cell["data-io-kb"] for cell in cells],
                                 ["" if value is None else str(float(value)) for value in (read, write)])
                if read == 0.01:
                    self.assertIn('>0.01 KB</td>', measured)
                    self.assertIn('>1.50 MB</td>', measured)
                for cell in cells:
                    self.assertNotIn("class", cell)
                    self.assertNotIn("title", cell)
        missing = re.search(r'<tr class="measured".*?</tr>', required_table(data, 1))[0]
        self.assertEqual(re.findall(r'<td data-sort="([^"]*)"[^>]*>', missing), [""] * 7)

    def test_focus_budget_comparison_boundaries(self):
        import copy
        from perf_report_ui import budget_comparison

        cases = [
            ("N", "Y", 2, 100, 3, "budget-high"),
            ("N", "Y", 2, 0, 1, "budget-low"),
            ("Y", "N", 100, 2, 3, "budget-high"),
            ("Y", "N", 0, 2, 1, "budget-low"),
            ("Y", "Y", 2, 10, 3, "budget-low"),
            ("Y", "Y", 10, 2, 3, "budget-high"),
            ("Y", "Y", 2, 10, 1, "budget-low"),
            ("Y", "Y", 2, 10, 2, "budget-low"),
            ("Y", "Y", 2, 10, 10, ""),
            ("N", "Y", 2, None, 2, ""),
            ("Y", "Y", 2, None, 1, ""),
            ("Y", "Y", 2, None, 3, ""),
            ("Y", "Y", None, 2, 1, "budget-low"),
            ("Y", "Y", None, 2, 3, "budget-high"),
            ("Y", "Y", 2, "—", 1, ""),
            ("N", "Y", 0, None, 1, "budget-high"),
            ("N", "Y", 0, None, 0, ""),
            ("N", "Y", 2, None, 0, "budget-low"),
            ("N", "N", 2, 2, 3, ""),
        ]
        for foreground, background, bg, fg, value, expected in cases:
            source = dict(D=foreground, E=background, F=bg, M=fg)
            original = copy.deepcopy(source)
            with self.subTest(case=(foreground, background, bg, fg, value)):
                self.assertEqual(budget_comparison(value, source, 0)[0], expected)
                self.assertEqual(source, original)
        for invalid in (None, "—", "2", True, float("nan"), float("inf")):
            with self.subTest(invalid=invalid):
                self.assertEqual(budget_comparison(invalid, dict(D="Y", M=2), 0), ("", ""))
                self.assertEqual(budget_comparison(1, dict(D="Y", M=invalid), 0), ("", ""))
        for column, (bg, fg) in enumerate(zip("FGHIJKL", "MNOPQRS")):
            source = dict(D="Y", E="Y", **{bg: 2, fg: 10})
            if column in (5, 6):
                for value in (0, 3, 10, 11):
                    self.assertEqual(budget_comparison(value, source, column), ("", ""))
                continue
            self.assertEqual(budget_comparison(3, source, column)[0], "budget-low")
            self.assertEqual(budget_comparison(11, source, column)[0], "budget-high")
            self.assertIn("前台标准：10", budget_comparison(3, source, column)[1])
            self.assertNotIn("后台", budget_comparison(3, source, column)[1])
            self.assertEqual(budget_comparison(1, source, column)[0], "budget-low")

    def test_focus_budget_colors_only_measured_cells(self):
        from perf_report_ui import required_table

        data = dict(required=[dict(name="com.auto.beardrive", module="应用服务", business="车控初始化服务", excel_row=7,
                                   budgets=dict(D="N", E="Y", F=2, G=0.6, H=2, I=0.6, J=150, K=0.2, L=0.3,
                                                M="—", N="—", O="—", P="—", Q="—", R="—", S="—"),
                                   segments=[dict(segment=0, status="collected", process_ids=["p0"])])],
                    processes=[dict(id="p0", pids=[123], metrics=dict(
                        cpu1c=dict(p95=3, max=1), rss_kb=dict(max=150 * 1024)))])
        rows = re.findall(r'<tr\b.*?</tr>', required_table(data, 0))[-3:]
        for row in rows[:2]:
            self.assertNotIn('class="budget-', row)
        cells = [attrs for tag, attrs in ReportMarkup(rows[2]).tags if tag == "td"]
        self.assertEqual([cell.get("class", "") for cell in cells],
                         ["budget-high", "budget-high", "budget-low", "budget-low", "", "", ""])
        self.assertIn("后台标准：2", cells[0]["title"])
        self.assertNotIn("前台", cells[0]["title"])
        missing = required_table(data, 1)
        self.assertNotIn('class="budget-', missing)

    def test_report_excel79_missing_entries_and_source(self):
        from perf_report import render_report
        from perf_report_data import REQUIRED_PROCESSES

        data = self.assert_report(render_report(self.store, self.load(self.s(1))))
        required = data["required"]
        self.assertEqual(len(required), len(REQUIRED_PROCESSES))
        self.assertEqual([item["excel_row"] for item in required],
                         [entry["excel_row"] for entry in REQUIRED_PROCESSES])
        self.assertEqual(data["processes"], [])
        from perf_report_ui import number, required_table
        html = required_table(data, 0)
        markup = ReportMarkup(html)
        headers = [a for tag, a in markup.tags if tag == "th" and a.get("scope") == "col"]
        self.assertEqual(len(headers), 9)
        controls = [a for tag, a in markup.tags if a.get("class") == "show-standards"]
        self.assertEqual(len(controls), 1)
        self.assertIn("checked", controls[0])
        groups = re.findall(r'<tbody class="focus-group".*?</tbody>', html)
        self.assertEqual(len(groups), len(REQUIRED_PROCESSES))
        for item, group in zip(required, groups):
            rows = re.findall(r'<tr\b.*?</tr>', group)
            self.assertEqual(len(rows), 3)
            self.assertEqual([len(re.findall(r'<t[dh]\b', row)) for row in rows], [9, 8, 8])
            self.assertIn('rowspan="3"', rows[0])
            self.assertNotIn('data-process=', group)
            from perf_metrics import round_metric
            source = item.get("budgets") or {}
            for row, columns in zip(rows[:2], ("FGHIJKL", "MNOPQRS")):
                values = re.findall(r'<td data-sort="([^"]*)">([^<]*)</td>', row)
                expected_pairs = []
                for c in columns:
                    v = source.get(c)
                    if isinstance(v, (int, float)):
                        v = round_metric(v)
                    expected_pairs.append(("0" if v == 0 else ("" if v is None else str(v)), number(v)))
                self.assertEqual(values, expected_pairs)
            self.assertEqual(re.findall(r'<td data-sort="([^"]*)"[^>]*>', rows[2]), [""] * 7)
        self.assertEqual(data["required_source"]["file"], "8255内部-资源分布策略.xlsx")
        self.assertEqual(data["required_source"]["sheet"], "Sheet1")
        self.assertEqual(data["required_source"]["sha256"],
                         "joyspace-sheet-F3w6YLO1OSknUuaIp0Sg")
        row_modules = {r["excel_row"]: r["module"] for r in REQUIRED_PROCESSES}
        for item in required:
            with self.subTest(row=item["excel_row"]):
                self.assertEqual(item["status"], "missing")
                self.assertTrue(item["missing"])
                self.assertEqual(item["matches"], [])
                self.assertEqual(item["candidates"], [])
                self.assertEqual(item["segments"], [dict(segment=0, status="missing", match=None,
                                                       process_ids=[], candidate_ids=[])])
                self.assertEqual(item["module"], row_modules[item["excel_row"]])
                self.assertTrue(item["business"])
                self.assertTrue(item["name"])
                self.assertEqual(item["truncated"],
                                 item["name"].startswith("com.android.webview:"))

    def test_report_excel_matching_is_segment_local_and_ambiguity_safe(self):
        from perf_report import render_report
        from perf_report_data import REQUIRED_PROCESSES

        webview = "com.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessServic"
        names = ["/system/bin/mediaserver64", "mediaserver64", "/system/bin/audioserver",
                 "/vendor/bin/logd", "/other/bin/logd", webview, webview + "e:0"]
        rows = self.s(100) + "".join(self.p(100, pid, name) for pid, name in enumerate(names, 1))
        rows += "DP,100,20,99999,1,/system/bin/surfaceflinger\n"
        rows += self.s(1) + self.p(1, name="/system/bin/logd")
        data = self.assert_report(render_report(self.store, self.load(rows)))
        required = {item["excel_row"]: item for item in data["required"]}
        # 合并后进程按 name 查找（segment=None, id=mpN）
        processes = {p["name"]: p for p in data["processes"]}
        # required 中 process_ids 仍为原始 store 层 ID（pN），映射到合并进程
        id_map = data["merged_process_id_map"]
        merged_by_id = {p["id"]: p for p in data["processes"]}
        def resolve(orig_id):
            # DP-only processes are filtered from visible list; their IDs are unmapped.
            mid = id_map.get(orig_id)
            return merged_by_id[mid] if mid else None
        self.assertEqual(len(required), len(REQUIRED_PROCESSES))
        # DP-only surfaceflinger is filtered from visible processes (p_records==0).
        self.assertEqual(len(processes), 8)

        row_of = {}
        for entry in REQUIRED_PROCESSES:
            row_of.setdefault(entry["name"], entry["excel_row"])
        expected = {
            row_of[names[0]]: ("collected", "exact", [names[0]], []),
            row_of["/system/bin/audioserver"]: ("collected", "exact", ["/system/bin/audioserver"], []),
            row_of["/system/bin/surfaceflinger"]: ("dp_only", "exact", ["/system/bin/surfaceflinger"], []),
            row_of["/system/bin/logd"]: ("pending_confirmation", "ambiguous", [],
                 ["/vendor/bin/logd", "/other/bin/logd"]),
            row_of[webview]: ("collected", "exact", [webview], []),
        }
        for row, item in required.items():
            with self.subTest(row=row):
                self.assertEqual([s["segment"] for s in item["segments"]], [0, 1])
                first, second = item["segments"]
                status, mode, match_names, cand_names = expected.get(row, ("missing", None, [], []))
                self.assertEqual((first["status"], first["match"]), (status, mode))
                # dp_only matches reference filtered processes; resolve returns None.
                resolved_names = [resolve(pid)["name"] if resolve(pid) else None
                                  for pid in first["process_ids"]]
                if status == "dp_only":
                    self.assertEqual(len(first["process_ids"]), len(match_names))
                else:
                    self.assertEqual(resolved_names, match_names)
                self.assertCountEqual([resolve(pid)["name"] for pid in first["candidate_ids"]], cand_names)
                later_names = ["/system/bin/logd"] if row == row_of["/system/bin/logd"] else []
                self.assertEqual(second["segment"], 1)
                self.assertEqual(second["status"], "collected" if later_names else "missing")
                self.assertEqual(second["match"], "exact" if later_names else None)
                self.assertEqual([resolve(pid)["name"] for pid in second["process_ids"]], later_names)
                self.assertEqual(second["candidate_ids"], [])
                self.assertEqual(len(item["matches"]), len(match_names + later_names))
                self.assertCountEqual(item["candidates"], first["candidate_ids"])
                self.assertEqual(item["missing"], not bool(match_names + later_names))
                self.assertEqual(item["status"], "collected" if later_names else status)
        assigned = {names[0]: [row_of[names[0]]],
                    "/system/bin/audioserver": [row_of["/system/bin/audioserver"]],
                    "/system/bin/logd": [row_of["/system/bin/logd"]],
                    webview: [row_of[webview]]}
        for name, process in processes.items():
            self.assertEqual(process["required_rows"], assigned.get(name, []), name)

    def test_report_webview_matching_and_measured_values(self):
        from perf_report import render_report
        from perf_report_data import REQUIRED_PROCESSES
        from perf_report_ui import required_table

        target = REQUIRED_PROCESSES[-1]["name"]
        full = target + ".SandboxedProcessService:0"
        cases = [
            ([target], "collected", "exact", target),
            ([full], "collected", "prefix", full),
            ([full + "1", full], "pending_confirmation", "candidate", None),
            ([target[:-4]], "pending_confirmation", "candidate", None),
            ([target + ".SandboxedProcessServic"], "pending_confirmation", "candidate", None),
            ([target, full], "collected", "exact", target),
            ([full.replace("process0:", "process1:")], "missing", None, None),
            ([target + ".SandboxedProcessService0:2"], "collected", "prefix",
             target + ".SandboxedProcessService0:2"),
            ([target + ".SandboxedProcessServiceEvil"], "pending_confirmation", "candidate", None),
            ([], "missing", None, None),
        ]
        text = ""
        for segment, (names, _, _, _) in enumerate(cases):
            ts = 2000 - segment * 100
            text += self.s(ts)
            text += "".join(self.p(ts, pid, name, cpu1c=12 * pid, rss_kb=1024 * pid)
                            for pid, name in enumerate(names, 1))
        text += self.s(100) + f"DP,100,1,100,1,{full}\n"
        cases.append(([full], "dp_only", "prefix", full))
        data = self.assert_report(render_report(self.store, self.load(text)))
        item = data["required"][-1]
        # required 中 process_ids 仍为原始 store 层 ID（pN），映射到合并进程
        id_map = data["merged_process_id_map"]
        merged_by_id = {p["id"]: p for p in data["processes"]}
        def resolve(orig_id):
            # DP-only processes are filtered from visible list; their IDs are unmapped.
            mid = id_map.get(orig_id)
            return merged_by_id[mid] if mid else None
        self.assertEqual(len(item["segments"]), len(cases))
        for segment, (names, status, mode, matched_name) in enumerate(cases):
            with self.subTest(segment=segment):
                result = item["segments"][segment]
                self.assertEqual((result["status"], result["match"]), (status, mode))
                matched = [resolve(pid) for pid in result["process_ids"]]
                # dp_only matches reference filtered processes (resolve returns None).
                resolved_names = [p["name"] if p else matched_name for p in matched]
                self.assertEqual(resolved_names, [matched_name] if matched_name else [])
                self.assertEqual(len(result["candidate_ids"]), len(names) if status == "pending_confirmation" else 0)
                html = required_table(dict(data, required=[item]), segment)
                if matched and matched[0]:
                    process = matched[0]
                    self.assertIn(REQUIRED_PROCESSES[-1]["excel_row"], process["required_rows"])
                    self.assertIn('<strong>' + matched_name + '</strong>', html)
                    self.assertIn('data-process="' + process["id"] + '"', html)
                else:
                    self.assertNotIn('data-process=', html)

    def test_report_voice_algorithm_segment_local(self):
        from perf_report import render_report
        from perf_report_data import REQUIRED_PROCESSES
        from perf_report_ui import required_table

        voice = "com.jd.jkc.joy.assistant:voice"
        child = voice + ":child"
        # Descending timestamps create separate segments.
        cases = [
            (self.p(700, name=voice, cpu1c=11), voice, "exact", "collected"),
            (self.p(600, name=voice, cpu1c=11), voice, "exact", "collected"),
            ("", None, None, "missing"),
            (f"DP,400,1,100,1,{voice}\n", voice, "exact", "dp_only"),
            (self.p(300, 2, child), None, None, "missing"),
        ]
        rows = "".join(self.s(700 - segment * 100) + records
                       for segment, (records, _, _, _) in enumerate(cases))
        data = self.assert_report(render_report(self.store, self.load(rows)))
        item = next(r for r in data["required"] if r["excel_row"] == 12)
        entry = next(r for r in REQUIRED_PROCESSES if r["excel_row"] == 12)
        self.assertEqual({key: item[key] for key in entry}, entry)
        self.assertEqual(item["business"], entry["business"])
        self.assertEqual(len(data["required"]), len(REQUIRED_PROCESSES))
        self.assertEqual(len(item["segments"]), len(cases))
        self.assertEqual(item["candidates"], [])
        # required 中 process_ids 仍为原始 store 层 ID（pN），映射到合并进程
        id_map = data["merged_process_id_map"]
        merged_by_id = {p["id"]: p for p in data["processes"]}
        def resolve(orig_id):
            # DP-only processes are filtered from visible list; their IDs are unmapped.
            mid = id_map.get(orig_id)
            return merged_by_id[mid] if mid else None
        for segment, (_, name, mode, status) in enumerate(cases):
            with self.subTest(segment=segment):
                result = item["segments"][segment]
                self.assertEqual(result["status"], status)
                self.assertEqual(result["match"], mode)
                matched = [resolve(pid) for pid in result["process_ids"]]
                # dp_only matches reference filtered processes (resolve returns None).
                self.assertEqual([p["name"] if p else name for p in matched], [name] if name else [])
                # 合并后同名进程跨段合并，required_rows 含所有段的匹配行
                for process in data["processes"]:
                    if process["name"] == name and name:
                        self.assertIn(12, process["required_rows"])
                html = required_table(dict(data, required=[item]), segment)
                if name:
                    self.assertIn("<strong>" + name + "</strong>", html)
                self.assertIn("语音算法", html)
                self.assertIn("Excel 行 12", html)
                self.assertIn("后台标准", html)
                self.assertIn("前台标准", html)
        self.assertEqual(item["matches"], [pid for s in item["segments"] for pid in s["process_ids"]])

    def test_report_updated_focus_names_and_budgets(self):
        from perf_report import render_report
        from perf_report_data import REQUIRED_PROCESSES
        from perf_report_ui import budget_comparison, required_table

        focus_names = [
            "com.auto.beardrive:remote",
            "com.jd.jkc.healing",
            "/vendor/bin/hw/vendor.qti.hardware.lights.service",
            "com.desaysv.ivi.vds.carlan",
            "/vendor/bin/hw/android.hardware.bluetooth@1.0-service",
            "/vendor/bin/hw/android.hardware.camera.provider@2.4-service_64",
            "com.android.webview:sandboxed_process0:org.chromium.content.app.SandboxedProcessServic",
        ]
        old_names = [
            "com.jd.jkc.heading", "jkc_backlight_service",
            "/vendor/bin/hw/android.hardware.bluetooth-service-qti",
            "/vendor/bin/hw/android.hardware.camera.provider@V1-qti-service",
            "com.android.webview:sandboxed_process0:org.chromium.content.app",
        ]
        entries = {r["excel_row"]: r for r in REQUIRED_PROCESSES}
        name_to_row = {}
        for entry in REQUIRED_PROCESSES:
            name_to_row.setdefault(entry["name"], entry["excel_row"])
        expected = {name_to_row[n]: n for n in focus_names}
        self.assertEqual({n: entries[n]["name"] for n in expected}, expected)
        module_counts = {}
        for r in REQUIRED_PROCESSES:
            module_counts[r["module"]] = module_counts.get(r["module"], 0) + 1
        for module in ("应用服务", "德赛西威", "奇瑞", "系统服务"):
            self.assertIn(module, module_counts)
        # Budgets come from the JoySpace sheet via REQUIRED_PROCESSES entries.
        budgeted_names = set(entries[n]["name"] for n in entries)
        budgeted = {e["name"]: (e.get("budgets") or {}) for e in REQUIRED_PROCESSES}
        self.assertTrue(set(n for n, b in budgeted.items() if b) <= budgeted_names
                         | {"com.jd.jkc.trip:jdpush", "com.jd.musicrhythm"})
        self.assertEqual(budgeted["com.auto.beardrive:remote"],
                         dict(D="N", E="Y", F=11, G=3.16, H=15, I=4.3, J=133,
                              K=0, L=0, **dict.fromkeys("MNOPQRS", "—")))
        self.assertEqual([budgeted["com.auto.beardrive"][c] for c in "DEFHJ"],
                         ["N", "Y", 2, 5, 150])
        # com.jd.jkc.store is now D=Y with foreground budgets; verify
        # budget_comparison works against the applicable foreground side.
        store_budget = budgeted["com.jd.jkc.store"]
        self.assertEqual(store_budget["D"], "Y")
        self.assertEqual(budget_comparison(100, store_budget, 0),
                         ("budget-high", "高于适用标准；前台标准：60.00"))
        self.assertEqual(budget_comparison(50, store_budget, 0),
                         ("budget-low", "低于适用标准；前台标准：60.00"))
        # IO columns (5, 6) never compare regardless of budgets.
        for column in (5, 6):
            self.assertEqual(budget_comparison(100, store_budget, column),
                             ("", ""))
        # Current exact names collect; retired names do not become aliases.
        # Truncated WebView name collects; shorter prefix remains candidate.
        text = self.s(100) + "".join(self.p(100, i, name) for i, name in enumerate(expected.values(), 1))
        text += self.s(1) + "".join(self.p(1, i, name) for i, name in enumerate(old_names, 1))
        data = self.assert_report(render_report(self.store, self.load(text)))
        required = {r["excel_row"]: r for r in data["required"]}
        for excel_row in expected:
            first, retired = required[excel_row]["segments"]
            self.assertEqual((first["status"], first["match"]), ("collected", "exact"))
            if entries[excel_row]["truncated"]:
                self.assertEqual(retired["status"], "pending_confirmation")
                self.assertEqual(retired["process_ids"], [])
                self.assertEqual(len(retired["candidate_ids"]), 1)
            else:
                self.assertEqual(retired["status"], "missing")
                self.assertEqual(retired["candidate_ids"], [])
        # A required item with no applicable budgets never highlights.
        no_budget_row = name_to_row["com.jd.jkc.store"]
        no_budget = dict(required[no_budget_row], segments=[dict(required[no_budget_row]["segments"][0],
                                                       status="collected", match="exact",
                                                       process_ids=["fake"], candidate_ids=[])],
                         budgets={})
        fake = dict(id="fake", name="com.jd.jkc.store", pids=[999],
                    metrics=dict(cpu1c=dict(p95=50, max=80), rss_kb=dict(max=200 * 1024)))
        html = required_table(dict(data, required=[no_budget], processes=[fake]), 0)
        self.assertNotIn("budget-high", html)
        self.assertNotIn("budget-low", html)

    def test_member_resources_independent_exact_scope_and_nulls(self):
        rows = self.s(1000) + self.p(1000, cpu1c=50, rss_kb=10, rd_kb=2)
        rows += self.p(1000, 2, "b", cpu1c=20)
        rows += self.s(1001) + self.p(1001, cpu1c=100, rss_kb=30, rd_kb=4)
        rows += self.s(1002) + self.p(1002, cpu1c=999) * 2
        rows += self.p(1002, 2, "b", cpu1c=40)
        rows += self.s(1003) + self.p(1003, name="renamed", cpu1c=999)
        rows += self.p(1003, 2, "b", cpu1c=60) + "DP,1003,3,10,1,dma\n"
        rows += self.s(1004) + self.p(1004, cpu1c=999)
        rows += self.s(1000) + self.p(1000, cpu1c=999)
        sid = self.load(rows)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.rss_kb',NULL) "
                       "WHERE session=? AND pid=2", (sid,))
        group = self.store.save_group(sid, self.config(start=1000, end=1003,
            members=[dict(pid=1, name="a"), dict(pid=2, name="b"), dict(pid=3, name="dma")]))
        self.store.save_report_settings(sid, dict(cpu_platform="test", kdmips_per_core=28.75))
        result = self.store.group_resources(sid, group["id"])
        a, b, dma = result["rows"]
        self.assertEqual(a["statistics"]["cpu1c"],
                         dict(count=2, min=50, avg=75, max=100, p95=100, p99=100))
        self.assertEqual(a["kdmips"], dict(min=14.38, avg=21.56, p95=28.75, p99=28.75, max=28.75))
        self.assertEqual(a["statistics"]["rd_kb"]["total"], 6)
        self.assertEqual(b["statistics"]["cpu1c"]["count"], 3)
        self.assertEqual(b["statistics"]["cpu1c"]["avg"], 40)
        self.assertEqual(b["statistics"]["rss_kb"],
                         dict(count=0, min=None, avg=None, max=None, p95=None, p99=None))
        self.assertEqual(dma["statistics"]["rd_kb"]["count"], 0)
        self.assertIsNone(dma["statistics"]["rd_kb"]["total"])
        self.assertTrue(all(v is None for v in dma["kdmips"].values()))
        self.assertEqual(self.store.group_analysis(sid, group["id"])["coverage"]["complete"], 0)
        self.store.save_report_settings(sid, {})
        self.assertTrue(all(v is None for v in self.store.group_resources(sid, group["id"])["rows"][0]["kdmips"].values()))
        self.store.save_group(sid, self.config(start=1001, end=1001), group["id"])
        self.assertEqual(self.store.group_resources(sid, group["id"])["rows"][0]["statistics"]["cpu1c"]["min"], 100)
        self.store.save_group(sid, self.config(start=2000, end=2001), group["id"])
        self.assertEqual(self.store.group_resources(sid, group["id"])["rows"][0]["statistics"]["cpu1c"]["count"], 0)

    def test_member_resources_nearest_rank_and_report_scenes(self):
        from perf_report import render_report
        from perf_report_ui import grid, number, statistics

        sid = self.load("".join(self.p(i, cpu1c=i, rss_kb=i) for i in range(1, 101)))
        baseline = render_report(self.store, sid)
        member = dict(pid=1, name="a", service_category="应用服务",
                      related_service="<unsafe>&", foreground="Y")
        group = self.store.save_group(sid, self.config(scene="后台", members=[member]))
        self.store.save_report_settings(sid, dict(cpu_platform="<platform>", kdmips_per_core=28.75))
        resources = self.store.group_resources(sid, group["id"])
        row = resources["rows"][0]
        self.assertEqual(row["statistics"]["cpu1c"],
                         dict(count=100, min=1, avg=50.5, max=100, p95=95, p99=99))
        for key, expected in dict(min=0.29, avg=14.52, p95=27.31,
                                  p99=28.46, max=28.75).items():
            self.assertAlmostEqual(row["kdmips"][key], expected)
        self.assertEqual(number(row["kdmips"]["p99"]), "28.46")
        self.assertEqual(resources["settings"]["cpu_platform"], "<platform>")
        report = grid(["平台", "关联服务", "分类"], [[resources["settings"]["cpu_platform"],
                      row["member"]["related_service"], row["member"]["service_category"]]])
        self.assertIn("&lt;platform&gt;", report)
        self.assertIn("&lt;unsafe&gt;&amp;", report)
        self.assertNotIn("<unsafe>", report)
        self.assertIn("应用服务", report)
        self.assertIn('>27.31</td>', statistics(row["statistics"]))
        self.assertIn('>28.75</td>', statistics(row["statistics"]))
        for scene in ("前台", "后台", "未标注"):
            with self.subTest(scene=scene):
                saved = self.store.save_group(sid, self.config(scene=scene, members=[member]), group["id"])
                updated = self.store.group_resources(sid, group["id"])
                self.assertEqual(updated["group"]["scene"], scene)
                self.assertEqual(updated["group"], saved)
                self.assertEqual(updated["rows"], resources["rows"])
                for key, value in member.items():
                    self.assertEqual(updated["rows"][0]["member"][key], value)
                self.assert_report_independent(sid, baseline)

    def test_resource_settings_validation_and_legacy_members(self):
        import json
        from perf_metrics import to_kdmips
        sid = self.load(self.p(1))
        for factor in (0, -1, True, "28.75", float("nan"), float("inf"), 10**1000):
            with self.subTest(factor=repr(factor)), self.assertRaises(ValueError):
                self.store.save_report_settings(sid, dict(cpu_platform="test", kdmips_per_core=factor))
        for settings in ({"kdmips_per_core": 1}, {"cpu_platform": " ", "kdmips_per_core": 1},
                         {"cpu_platform": "a" * 121}, {"cpu_platform": None}, []):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.store.save_report_settings(sid, settings)
        self.assertEqual(to_kdmips(50, 28.75), 14.38)
        self.assertIsNone(to_kdmips(50, None))
        self.assertIsNone(to_kdmips(1e308, 1e308))
        for changes in (dict(service_category="invalid"), dict(service_category=[]),
                        dict(related_service="x" * 2001), dict(related_service=None)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.save_group(sid, self.config(members=[dict(pid=1, name="a", **changes)]))
        group = self.store.save_group(sid, self.config(members=[dict(pid=1, name="a")]))
        with self.store.connect() as db:
            legacy = json.loads(db.execute("SELECT config FROM process_groups WHERE id=?", (group["id"],)).fetchone()[0])
            for member in legacy["members"]:
                member.pop("service_category")
                member.pop("related_service")
            encoded = json.dumps(legacy)
            db.execute("UPDATE process_groups SET config=? WHERE id=?", (encoded, group["id"]))
        old_settings = dict(hardware="旧设备")
        self.store.save_report_settings(sid, old_settings)
        reopened = Store(self.store.path)
        self.assertEqual(reopened.report_settings(sid), old_settings)
        self.assertEqual(reopened.group(sid, group["id"]), group)
        self.assertEqual(reopened.groups(sid), [group])
        result = reopened.group_resources(sid, group["id"])
        self.assertEqual(result["settings"], dict(cpu_platform="", kdmips_per_core=None))
        self.assertEqual(result["rows"][0]["member"]["service_category"], "未分类")
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT config FROM process_groups WHERE id=?", (group["id"],)).fetchone()[0], encoded)

    def test_report_manual_fields_escaped_and_single_member(self):
        from perf_report import render_report
        from perf_report_ui import esc, grid

        fields = ("hardware", "software", "tester", "test_notes", "worst_scenarios",
                  "analysis", "criteria", "conclusion", "conclusion_notes")
        payload = '<script>alert("unsafe & \'quoted\'")</script>'
        sid = self.load(self.s(1) + self.p(1, name=payload))
        baseline = render_report(self.store, sid)
        settings = {field: field + payload for field in fields}
        self.store.save_report_settings(sid, settings)
        group = self.store.save_group(sid, self.config(name="group" + payload, description="desc" + payload,
                              scene="前台", start=1, end=1, members=[dict(pid=1, name=payload,
                              process_type="type" + payload, purpose="purpose" + payload,
                              foreground="Y", background="N")]))
        self.assertEqual(self.store.report_settings(sid), settings)
        self.assertEqual(self.store.group(sid, group["id"]), group)
        manual = grid(fields, [[settings[field] for field in fields]])
        for value in settings.values():
            self.assertIn(esc(value), manual)
            self.assertNotIn(value, manual)
        member = group["members"][0]
        metadata = grid(["组", "说明", "类型", "用途", "前台", "后台"], [[
            group["name"], group["description"], member["process_type"], member["purpose"],
            member["foreground"], member["background"]]])
        for prefix in ("group", "desc", "type", "purpose"):
            self.assertIn(esc(prefix + payload), metadata)
            self.assertNotIn(prefix + payload, metadata)
        self.assertIn('data-sort="Y">Y</td><td data-sort="N">N</td>', metadata)
        analyses = {kind: self.store.group_analysis(sid, group["id"], kind) for kind in ("P", "DP")}
        self.assertEqual(len(group["members"]), 1)
        self.assertEqual(analyses["DP"]["coverage"]["missing"], 1)
        for metric in analyses["DP"]["statistics"]["metrics"].values():
            self.assert_metric(metric, 0, [None] * 5)
        self.assertEqual(analyses["P"]["statistics"]["samples"], 1)
        self.assertIn(esc(payload), baseline)
        self.assertEqual(self.assert_report(baseline)["processes"][0]["name"], payload)
        self.assert_report_independent(sid, baseline)
        for conclusion in ("待评估", "准入", "有条件准入", "不准入"):
            saved = self.store.save_report_settings(sid, dict(conclusion=conclusion))
            self.assertEqual(self.store.report_settings(sid), saved)
            self.assertEqual(saved["conclusion"], conclusion)
            self.assert_report_independent(sid, baseline)

    def test_report_group_offset_peaks_k_and_analysis_reuse(self):
        from unittest.mock import patch
        from perf_report import render_report
        from perf_report_ui import number, scaled, statistics

        rows = "".join(self.s(i) + self.p(i, cpu=i, cpu1c=8*i, rss_kb=i*1024) +
                       self.p(i, 2, "b", cpu=101-i, cpu1c=8*(101-i), rss_kb=(101-i)*1024) +
                       f"DP,{i},1,{i*1024},1,a\nDP,{i},2,{(101-i)*1024},2,b\n"
                       for i in range(1, 101))
        sid = self.load(rows)
        group = self.store.save_group(sid, self.config())
        self.store.save_report_settings(sid, dict(cpu_platform="测试平台", kdmips_per_core=28.75))
        analyses = {kind: self.store.group_analysis(sid, group["id"], kind) for kind in ("P", "DP")}
        factor = self.store.report_settings(sid)["kdmips_per_core"]
        with patch.object(self.store, "group_analysis", wraps=self.store.group_analysis) as analysis:
            module = statistics(analyses["P"]["statistics"]["metrics"])
        analysis.assert_not_called()
        metrics = analyses["P"]["statistics"]["metrics"]
        self.assert_metric(metrics["cpu1c"], 100, [808] * 5)
        self.assert_metric(metrics["rss_kb"], 100, [101 * 1024] * 5)
        self.assert_metric(analyses["DP"]["statistics"]["metrics"]["size_kb"], 100, [101 * 1024] * 5)
        self.assert_metric(analyses["DP"]["statistics"]["metrics"]["objs"], 100, [3] * 5)
        self.assertEqual(analyses["P"]["coverage"],
                         dict(cycles=100, complete=100, partial=0, missing=0, duplicates=0))
        for key in ("p95", "p99", "max"):
            from perf_metrics import to_kdmips
            self.assertEqual(number(to_kdmips(metrics["cpu1c"][key], factor)), "232.30")
            self.assertEqual(scaled(metrics["rss_kb"][key], 1024), 101)
        self.assertIn('>232.30</td>', module)
        self.assertIn('>103,424.00</td>', module)  # Raw statistics retain their KB unit.
        for field in ("rd_kb", "wr_kb", "rchar_kb", "wchar_kb"):
            m = metrics[field]
            self.assertEqual(m["count"], 100)
            self.assertEqual(m["total"], m["avg"] * 100)
        baseline = render_report(self.store, sid)
        self.assert_report_independent(sid, baseline)
        overlap = self.store.save_group(sid, self.config(name="重叠组"))
        self.assertEqual(self.store.group_analysis(sid, overlap["id"])["statistics"]["metrics"],
                         analyses["P"]["statistics"]["metrics"])
        self.assertEqual(scaled(analyses["DP"]["statistics"]["metrics"]["size_kb"]["max"], 1024), 101)
        self.assert_report_independent(sid, baseline)

    def test_report_low_coverage_null_duplicate_and_empty_scope(self):
        from perf_report import render_report
        from perf_report_ui import statistics

        rows = self.s(1) + self.p(1) + self.p(1, 2, "b") + "DP,1,1,100,2,a\nDP,1,2,200,3,b\n"
        rows += self.s(2) + self.p(2) + self.s(3)
        rows += self.s(4) + self.p(4) + self.p(4) + self.p(4, 2, "b") + "DP,4,1,50,1,a\n"
        rows += self.s(5) + self.p(5) + self.p(5, 2, "b")
        sid = self.load(rows)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.cpu',NULL) "
                       "WHERE session=? AND ts=5 AND pid=2", (sid,))
        group = self.store.save_group(sid, self.config())
        analyses = {kind: self.store.group_analysis(sid, group["id"], kind) for kind in ("P", "DP")}
        self.assertEqual(analyses["P"]["coverage"],
                         dict(cycles=5, complete=2, partial=2, missing=1, duplicates=1))
        self.assertEqual(analyses["DP"]["coverage"],
                         dict(cycles=5, complete=1, partial=1, missing=3, duplicates=0))
        metrics = analyses["P"]["statistics"]["metrics"]
        self.assertEqual(metrics["cpu"]["count"], 1)
        self.assertEqual(metrics["rss_kb"]["count"], 2)
        for field, percent in (("cpu", 20), ("rss_kb", 40)):
            self.assertEqual(metrics[field]["count"] / analyses["P"]["statistics"]["samples"] * 100, percent)
        # 完整周期只说明成员记录齐全，字段缺失不应补零。
        self.assertGreater(analyses["P"]["coverage"]["complete"], metrics["cpu"]["count"])
        baseline = render_report(self.store, sid)
        self.assert_report_independent(sid, baseline)
        group = self.store.save_group(sid, self.config(start=10, end=20), group["id"])
        analyses = {kind: self.store.group_analysis(sid, group["id"], kind) for kind in ("P", "DP")}
        for analysis in analyses.values():
            self.assertEqual(analysis["series"], dict(points=[], total=0, sampled=False))
            self.assertEqual(analysis["coverage"],
                             dict(cycles=0, complete=0, partial=0, missing=0, duplicates=0))
            result = analysis["statistics"]
            self.assertEqual(result["samples"], 0)
            self.assertIsNone(result["start"])
            self.assertIsNone(result["end"])
            for metric in result["metrics"].values():
                self.assert_metric(metric, 0, [None] * 5)
            self.assertIn('data-sort="">—</td>', statistics(result["metrics"]))
        self.assert_report_independent(sid, baseline)

    def test_cycle_sum_before_peak_percentiles_and_increments(self):
        text = "".join(self.s(i) + self.p(i, cpu=i, cpu1c=8*i, rss_delta_kb=-10) +
                       self.p(i, 2, "b", cpu=101-i, cpu1c=8*(101-i), rss_delta_kb=3)
                       for i in range(1, 101))
        sid = self.load(text)
        group = self.store.save_group(sid, self.config())
        result = self.store.group_analysis(sid, group["id"])
        stats = result["statistics"]
        self.assertEqual(stats["samples"], 100)
        cpu = stats["metrics"]["cpu"]
        self.assertEqual([cpu[k] for k in ("count", "min", "avg", "max", "p95", "p99")],
                         [100, 101, 101, 101, 101, 101])
        self.assertEqual(stats["metrics"]["cpu1c"]["max"], 808)
        self.assertEqual(stats["metrics"]["rss_delta_kb"]["total"], -700)
        self.assertNotIn("wait", stats["metrics"])
        self.assertEqual(stats["categories"], {})
        self.assertNotIn("wait", result["series"]["points"][0])
        self.assertEqual(result["coverage"], dict(cycles=100, complete=100, partial=0, missing=0, duplicates=0))
        group = self.store.save_group(sid, self.config(members=[dict(pid=1, name="a")]), group["id"])
        cpu = self.store.group_analysis(sid, group["id"])["statistics"]["metrics"]["cpu"]
        self.assertEqual((cpu["avg"], cpu["p95"], cpu["p99"]), (50.5, 95, 99))
        self.assertEqual(self.store.statistics(sid, "P", pid=1)["metrics"]["wait"]["count"], 100)

    def test_missing_duplicate_null_and_low_frequency_dp(self):
        text = self.s(1) + self.p(1) + self.p(1, 2, "b")
        text += "DP,1,1,100,2,a\nDP,1,2,200,3,b\n"
        text += self.s(2) + self.p(2)
        text += self.s(3)
        text += self.s(4) + self.p(4) + self.p(4) + self.p(4, 2, "b")
        text += "DP,4,1,50,1,a\n"
        text += self.s(5) + self.p(5) + self.p(5, 2, "b")
        sid = self.load(text)
        with self.store.connect() as db:
            db.execute("UPDATE records SET data=json_set(data,'$.cpu',NULL) "
                       "WHERE session=? AND ts=5 AND pid=2", (sid,))
        group = self.store.save_group(sid, self.config())
        result = self.store.group_analysis(sid, group["id"])
        self.assertEqual(result["coverage"], dict(cycles=5, complete=2, partial=2, missing=1, duplicates=1))
        self.assertEqual(result["statistics"]["metrics"]["cpu"]["count"], 1)
        self.assertEqual(result["statistics"]["metrics"]["rss_kb"]["count"], 2)
        for point in result["series"]["points"][1:]:
            self.assertIsNone(point["cpu"])
        dp = self.store.group_analysis(sid, group["id"], "DP")
        self.assertEqual(dp["coverage"], dict(cycles=5, complete=1, partial=1, missing=3, duplicates=0))
        self.assertEqual(dp["statistics"]["metrics"]["size_kb"]["avg"], 300)
        self.assertEqual(dp["statistics"]["metrics"]["objs"]["max"], 5)
        self.assertIsNone(dp["series"]["points"][3]["size_kb"])


    def test_time_segment_and_exact_identity(self):
        text = self.p(10) + self.p(10, 2, "b") + self.s(20) + self.p(20, 1, "renamed")
        text += self.p(20, 2, "b") + self.s(30) + self.p(30) + self.p(30, 2, "b")
        text += self.s(10) + self.p(10, cpu=999) + self.p(10, 2, "b", cpu=999)
        sid = self.load(text)
        group = self.store.save_group(sid, self.config(start=10, end=20))
        result = self.store.group_analysis(sid, group["id"])
        self.assertEqual(result["coverage"], dict(cycles=2, complete=1, partial=1, missing=0, duplicates=0))
        self.assertEqual((result["statistics"]["start"], result["statistics"]["end"]), (10, 20))
        self.assertLess(result["statistics"]["metrics"]["cpu"]["max"], 999)
        self.store.save_group(sid, self.config(start=21, end=29), group["id"])
        empty = self.store.group_analysis(sid, group["id"])
        self.assertEqual(empty["coverage"]["cycles"], 0)
        self.assertEqual(empty["series"], dict(points=[], total=0, sampled=False))
        self.assertIsNone(empty["statistics"]["metrics"]["rss_delta_kb"]["total"])
        dp_sid = self.load("DP,1,1,100,2,a\nDP,1,2,200,3,b\n")
        dp_group = self.store.save_group(dp_sid, self.config())
        self.assertEqual(self.store.group_analysis(dp_sid, dp_group["id"])["coverage"]["missing"], 1)

    def test_crud_settings_persistence_and_cascade(self):
        import sqlite3
        import uuid
        sid = self.load(self.p(1) + self.p(1, 2, "b"))
        self.assertEqual(self.store.groups(sid), [])
        self.assertEqual(self.store.report_settings(sid), {})
        group = self.store.save_group(sid, self.config())
        uuid.UUID(group["id"])
        self.assertEqual(group["members"][0]["foreground"], "待填写")
        self.assertEqual(self.store.group(sid, group["id"]), group)
        settings = dict(title="报告", nested=dict(groups=[group["id"]]))
        self.assertEqual(self.store.save_report_settings(sid, settings), settings)
        reopened = Store(self.store.path)
        self.assertEqual(reopened.report_settings(sid), settings)
        self.assertEqual(reopened.groups(sid), [group])
        replacement = self.store.save_group(sid, self.config(name="修改", scene="前台"), group["id"])
        self.assertEqual(replacement["id"], group["id"])
        self.assertEqual(reopened.group(sid, group["id"])["name"], "修改")
        self.assertTrue(self.store.delete_group(sid, group["id"]))
        self.assertFalse(self.store.delete_group(sid, group["id"]))
        with self.assertRaises(KeyError):
            self.store.group(sid, group["id"])
        self.store.save_group(sid, self.config())
        self.store.save_session_note(sid, "备注内容")
        self.assertTrue(self.store.delete(sid))
        with self.store.connect() as db:
            for table in ("process_groups", "report_settings", "session_notes"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO process_groups VALUES ('missing','id','{}')")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO report_settings VALUES ('missing','{}')")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO session_notes VALUES ('missing','x',0)")
        operations = [lambda: self.store.groups(sid), lambda: self.store.group(sid, "x"),
                      lambda: self.store.save_group(sid, self.config()),
                      lambda: self.store.delete_group(sid, "x"), lambda: self.store.report_settings(sid),
                      lambda: self.store.save_report_settings(sid, {}),
                      lambda: self.store.session_note(sid), lambda: self.store.save_session_note(sid, ""),
                      lambda: self.store.group_analysis(sid, "x")]
        for operation in operations:
            with self.assertRaises(KeyError):
                operation()

    def test_session_note_roundtrip_and_persistence(self):
        sid = self.load(self.p(1) + self.p(1, 2, "b"))
        self.assertEqual(self.store.session_note(sid), "")
        self.assertEqual(self.store.save_session_note(sid, "版本 v2.1，冷启动采集"), "版本 v2.1，冷启动采集")
        self.assertEqual(self.store.session_note(sid), "版本 v2.1，冷启动采集")
        self.assertEqual(self.store.save_session_note(sid, "更新：温启动"), "更新：温启动")
        self.assertEqual(self.store.session_note(sid), "更新：温启动")
        self.assertEqual(self.store.save_session_note(sid, ""), "")
        self.assertEqual(self.store.session_note(sid), "")
        self.store.save_session_note(sid, "持久化检查")
        reopened = Store(self.store.path)
        self.assertEqual(reopened.session_note(sid), "持久化检查")

    def test_validation_and_session_group_limit(self):
        sid = self.load(self.p(1) + self.p(1, 2, "b"))
        invalid = [dict(name=""), dict(segment=1), dict(segment=True), dict(members=[]),
                   dict(members=[dict(pid=1, name="a")] * 51),
                   dict(members=[dict(pid=1, name="a")] * 2),
                   dict(members=[dict(pid=1, name="b")]), dict(start=3, end=2),
                   dict(start=True), dict(scene="未知"), dict(description=[]),
                   dict(members=[dict(pid=1, name="a", foreground="yes")]),
                   dict(members=[dict(pid=1, name="a", purpose=3)]),
                   dict(members=[dict(pid=1, name="a", background=[])]),
                   dict(members=[dict(pid=True, name="a")])]
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.save_group(sid, self.config(**changes))
        with self.assertRaises(KeyError):
            self.store.save_group(sid, self.config(), "unknown")
        groups = [self.store.save_group(sid, self.config(name=str(i))) for i in range(20)]
        with self.assertRaises(ValueError):
            self.store.save_group(sid, self.config())
        self.store.save_group(sid, self.config(name="replace at cap"), groups[0]["id"])
        self.assertEqual(len(self.store.groups(sid)), 20)
        other = self.load(self.p(2) + self.p(2, 2, "b"))
        with self.assertRaises(KeyError):
            self.store.save_group(other, self.config(), groups[0]["id"])
        self.assertFalse(self.store.delete_group(other, groups[0]["id"]))
        for kind, limit in (("S", 600), ("P", 0), ("P", True)):
            with self.assertRaises(ValueError):
                self.store.group_analysis(sid, groups[0]["id"], kind, limit)

    def test_sample_nulls_extrema_and_hard_limit(self):
        text = "".join(self.s(i) + (self.p(i, cpu=99 if i == 451 else 1) +
                       self.p(i, 2, "b", cpu=1) if i % 5 else "") for i in range(1000))
        sid = self.load(text)
        group = self.store.save_group(sid, self.config())
        for limit in (1, 2, 10, 60, 600):
            series = self.store.group_analysis(sid, group["id"], limit=limit)["series"]
            self.assertTrue(series["sampled"])
            self.assertLessEqual(len(series["points"]), limit)
            self.assertEqual(series["total"],1000)
            self.assertEqual(max(p["cpu"] for p in series["points"] if p["cpu"] is not None), 100)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0], 0)

    def test_duplicate_does_not_replace_member_or_join_same_timestamp(self):
        sid = self.load("DP,1,1,100,2,a\nDP,1,1,200,3,a\nDP,2,2,300,4,b\nD,3,1,1\n")
        # Model separate cycles sharing a timestamp; cycle, not ts, is the join key.
        with self.store.connect() as db:
            db.execute("UPDATE records SET ts=1,data=json_set(data,'$.ts',1) "
                       "WHERE session=? AND cycle=2", (sid,))
        group = self.store.save_group(sid, self.config())
        result = self.store.group_analysis(sid, group["id"], "DP")
        self.assertEqual(result["coverage"], dict(cycles=3, complete=0, partial=2, missing=1, duplicates=1))
        self.assertEqual(result["statistics"]["metrics"]["size_kb"]["count"], 0)
        self.assertTrue(all(p["size_kb"] is None for p in result["series"]["points"]))
        with self.store.connect() as db:
            db.execute("UPDATE records SET cycle=1 WHERE session=? AND cycle=2", (sid,))
        result = self.store.group_analysis(sid, group["id"], "DP")
        self.assertEqual(result["coverage"], dict(cycles=2, complete=0, partial=1, missing=1, duplicates=1))
        self.assertIsNone(result["statistics"]["metrics"]["size_kb"]["max"])

    def test_fifty_members_and_explicit_identity_only(self):
        text = "".join(self.p(1, i, "shared-name", cpu=1) for i in range(50))
        text += self.p(1, 1, "renamed", cpu=1)
        sid = self.load(text)
        members = [dict(pid=i, name="shared-name") for i in range(50)]
        group = self.store.save_group(sid, self.config(members=members))
        result = self.store.group_analysis(sid, group["id"])
        self.assertEqual(result["statistics"]["metrics"]["cpu"]["max"], 50)
        group = self.store.save_group(sid, self.config(members=[dict(pid=1, name="shared-name"),
                                     dict(pid=1, name="renamed")]), group["id"])
        self.assertEqual(self.store.group_analysis(sid, group["id"])["coverage"]["complete"], 1)

    def test_large_group_totals_do_not_overflow(self):
        text = "".join(self.p(i, rd_kb=2**64-1) + self.p(i, 2, "b", rd_kb=2**64-1)
                       for i in (1, 2))
        sid = self.load(text)
        group = self.store.save_group(sid, self.config())
        metric = self.store.group_analysis(sid, group["id"])["statistics"]["metrics"]["rd_kb"]
        self.assertEqual(metric["total"], float(4 * (2**64-1)))


class ApiTests(ReportAssertions, unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from perf_api import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = create_app(Path(self.temp.name) / "api.sqlite3")
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8765")
        self.addCleanup(self.client.close)
        self.client.__enter__()
        # Run application shutdown (including diagnostic drain) before temp cleanup.
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"X-Session-Token": self.client.get("/api/token").json()["token"]}

    def upload(self, text=SAMPLE, title="接口测试", device_name=None):
        data = {} if title is None else {"title": title}
        if device_name is not None:
            data["device_name"] = device_name
        return self.client.post("/api/import", headers=self.headers,
                                files=[("files", ("perf.log", text.encode(), "text/plain"))], data=data)

    def test_import_accepts_device_name_with_legacy_title(self):
        response = self.upload(title='<script>alert("old")</script>', device_name="车机")
        self.assertEqual(response.status_code, 200, response.text)
        name = self.app.state.store.session(response.json()["id"])["name"]
        self.assertRegex(name, r"^本地导入_[0-9]{12}$")
        self.assertNotIn("script", name)

    def test_import_device_name_legacy_title_and_duplicate(self):
        response = self.upload(title=None, device_name="  车机/主机\\A  ")
        self.assertEqual(response.status_code, 200, response.text)
        sid = response.json()["id"]
        before = self.client.get(f"/api/sessions/{sid}", headers=self.headers).json()
        stamp = datetime.fromtimestamp(946684800.123).strftime("%Y%m%d%H%M")
        self.assertEqual(before["name"], f"本地导入_{stamp}")
        summary = before["summary"]
        self.assertEqual(summary["capture_method"], "本地导入")
        self.assertEqual(summary["device_name"], "车机_主机_A")
        self.assertEqual(summary["capture_started_at"], 946684800123)
        self.assertEqual(summary["naming_time_source"], "first_record")
        for changes in ({"title": "新标题"}, {"title": None, "device_name": "新设备"}):
            with self.subTest(changes=changes):
                duplicate = self.upload(**changes)
                self.assertEqual(duplicate.json(), {"id": sid, "duplicate": True})
                self.assertEqual(self.client.get(f"/api/sessions/{sid}", headers=self.headers).json(), before)

    def test_import_device_name_validation_and_utf8_boundary(self):
        self.assertEqual(self.upload(title=None, device_name="车" * 121).status_code, 400)
        invalid = self.client.post("/api/import", headers=self.headers, files=[
            ("files", ("perf.log", SAMPLE.encode())), ("device_name", ("device.txt", b"unit")),
        ])
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(self.app.state.store.sessions(), [])
        response = self.upload(title=None, device_name="车" * 120)
        self.assertEqual(response.status_code, 200, response.text)
        session = self.app.state.store.session(response.json()["id"])
        self.assertEqual(session["summary"]["device_name"], "车" * 60)
        self.assertLessEqual(len((session["name"] + ".html").encode()), 255)

    def test_local_top_source_remains_local_import(self):
        text = ("========== Top 采集 #1 时间: 2026-07-01 12:00:00 UTC ==========\n"
                "800%cpu 160%user 0%nice 80%sys 520%idle 16%iow 8%irq 16%sirq\n")
        response = self.upload(text, title=None, device_name="本地车机")
        self.assertEqual(response.status_code, 200, response.text)
        session = self.app.state.store.session(response.json()["id"])
        summary = session["summary"]
        self.assertEqual(summary["source_format"], "top")
        self.assertEqual(summary["capture_method"], "本地导入")
        self.assertEqual(summary["naming_time_source"], "first_record")
        self.assertEqual(summary["capture_started_at"], summary["first_ts"])
        self.assertEqual(session["name"], capture_naming(first_ts=summary["first_ts"])["name"])

    def test_app_version(self):
        from perf_version import VERSION
        response = self.client.get("/api/version", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"version": VERSION})
        self.assertEqual(self.app.version, VERSION)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get("/api/version").status_code, 403)
        self.assertEqual(self.client.get("/api/version", headers={
            **self.headers, "Origin": "http://evil.example",
        }).status_code, 403)

    def test_compact_report_api_and_stream(self):
        from perf_report_compact import REPORT_CSP
        sid = self.upload().json()['id']
        base = f'/api/sessions/{sid}/report'
        response = self.client.get(base + '?style=compact', headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn('text/html', response.headers['content-type'])
        name = self.app.state.store.session(sid)['name'] + '.html'
        self.assertEqual(response.headers['content-disposition'],
                         "attachment; filename*=UTF-8''" + quote(name, safe=""))
        self.assertEqual(response.headers['content-security-policy'], REPORT_CSP + '; sandbox allow-scripts allow-modals')
        self.assertIn('data-report-style="compact"', response.text)
        stream = self.client.get(base + '/stream?style=compact', headers=self.headers)
        self.assertEqual(stream.status_code, 200)
        events = [json.loads(line) for line in stream.text.splitlines() if line]
        self.assertTrue(any(event.get('type') == 'result' and event.get('data') == base + '?style=compact' for event in events), events)
        for suffix in ('', '/stream'):
            self.assertEqual(self.client.get(base + suffix + '?style=invalid', headers=self.headers).status_code, 422)
            self.assertEqual(self.client.get(base + suffix + '?style=compact').status_code, 403)
        default = self.client.get(base, headers=self.headers)
        self.assertEqual(default.status_code, 200)
        self.assertNotIn('data-report-style="compact"', default.text)

    def test_session_note_api_and_report_injection(self):
        sid = self.upload().json()["id"]
        base = f"/api/sessions/{sid}/note"
        self.assertEqual(self.client.get(base, headers=self.headers).json(), {"note": ""})
        saved = self.client.put(base, headers=self.headers, json={"note": "版本 v2.1，冷启动采集"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json(), {"note": "版本 v2.1，冷启动采集"})
        self.assertEqual(self.client.get(base, headers=self.headers).json(),
                         {"note": "版本 v2.1，冷启动采集"})
        for style in ("default", "compact"):
            with self.subTest(style=style):
                report = self.client.get(f"/api/sessions/{sid}/report",
                                         params={"style": style}, headers=self.headers)
                self.assertEqual(report.status_code, 200, report.text[:500])
                self.assertIn('id="session-note"', report.text)
                self.assertIn('data-note="', report.text)
                self.assertIn("版本 v2.1，冷启动采集", report.text)
                self.assertNotIn('id="session-note" hidden', report.text)
        # 备注内容 HTML 转义，防止 XSS
        self.client.put(base, headers=self.headers, json={"note": "<script>alert(1)</script>"})
        xss = self.client.get(f"/api/sessions/{sid}/report", headers=self.headers)
        self.assertNotIn("<script>alert(1)</script>", xss.text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", xss.text)
        # 清空备注后区块隐藏且旧文本消失（注入在 serve 时，不进缓存）
        self.client.put(base, headers=self.headers, json={"note": ""})
        cleared = self.client.get(f"/api/sessions/{sid}/report", headers=self.headers)
        self.assertIn('id="session-note" hidden', cleared.text)
        self.assertNotIn("版本 v2.1", cleared.text)
        self.assertNotIn("alert(1)", cleared.text)

    def test_session_note_api_validation(self):
        sid = self.upload().json()["id"]
        base = f"/api/sessions/{sid}/note"
        self.assertEqual(self.client.put(base, headers=self.headers,
                                         json={"note": "x" * 4001}).status_code, 422)
        self.assertEqual(self.client.put(base, headers=self.headers,
                                         json={"note": "x", "extra": 1}).status_code, 422)
        self.assertEqual(self.client.get("/api/sessions/missing/note",
                                         headers=self.headers).status_code, 404)
        self.assertEqual(self.client.put("/api/sessions/missing/note", headers=self.headers,
                                         json={"note": "x"}).status_code, 404)
        self.assertEqual(self.client.get(base).status_code, 403)
        self.assertEqual(self.client.put(base, json={"note": "x"}).status_code, 403)
        boundary = self.client.put(base, headers=self.headers, json={"note": "x" * 4000})
        self.assertEqual(boundary.status_code, 200, boundary.text)
        self.assertEqual(self.app.state.store.session_note(sid), "x" * 4000)

    def test_report_download_names_are_safe_for_both_styles(self):
        imported = self.upload(title=None, device_name="车机 A")
        self.assertEqual(imported.status_code, 200, imported.text)
        sid = imported.json()["id"]
        store = self.app.state.store
        original = store.session(sid)["name"]
        # Legacy persisted names bypass import sanitization and must still be safe.
        for name in (original, '../车机\\路径";\r\nX-Injected: yes\x00\u202e', "车😀" * 120, " . "):
            with store.connect() as db:
                db.execute("UPDATE sessions SET name=? WHERE id=?", (name, sid))
            headers = []
            for style in ("default", "compact"):
                with self.subTest(name=name, style=style):
                    response = self.client.get(f"/api/sessions/{sid}/report",
                                               params={"style": style}, headers=self.headers)
                    self.assertEqual(response.status_code, 200)
                    disposition = response.headers["content-disposition"]
                    prefix = "attachment; filename*=UTF-8''"
                    self.assertTrue(disposition.startswith(prefix))
                    disposition.encode("ascii")
                    filename = unquote(disposition[len(prefix):], errors="strict")
                    self.assertEqual(filename, safe_filename(name, fallback="report") + ".html")
                    self.assertEqual(disposition, prefix + quote(filename, safe=""))
                    self.assertNotRegex(filename, r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')
                    self.assertLessEqual(len(filename.encode("utf-8")), 255)
                    self.assertNotIn("x-injected", response.headers)
                    headers.append(disposition)
            self.assertEqual(headers[0], headers[1])

    def test_compare_api_validation(self):
        a = self.upload().json()["id"]
        b = self.upload(SAMPLE.replace("42.04", "50.04")).json()["id"]
        params = dict(baseline=a, target=b)
        response = self.client.get("/api/compare", params=params, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertAlmostEqual(response.json()["system"]["cpu_total"]["statistics"]["avg"]["delta"], 8)
        dp = next(p for p in response.json()["processes"] if p["name"] == "/system/bin/surfaceflinger")
        self.assertEqual(dp["metrics"]["cpu1c"]["baseline_count"], 0)
        self.assertIsNone(dp["metrics"]["cpu1c"]["statistics"]["avg"]["delta"])
        self.assertEqual(self.client.get("/api/compare", params=params).status_code, 403)
        for override, status in ((dict(target=a), 400), (dict(target="missing"), 404),
                                 (dict(baseline_segment=999), 400), (dict(target_segment=-1), 422),
                                 (dict(target_segment="bad"), 422), (dict(target_segment=2**63), 422)):
            with self.subTest(override=override):
                result = self.client.get("/api/compare", params=dict(params, **override), headers=self.headers)
                self.assertEqual(result.status_code, status, result.text)
        scoped = self.client.get("/api/compare", params=dict(params, baseline_segment=0, target_segment=0), headers=self.headers)
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertEqual(scoped.json()["baseline"]["segments"], 1)

    def test_report_stream_progress_cache_and_result(self):
        from unittest.mock import patch
        from perf_report_data import build_report_data
        sid = self.upload().json()["id"]
        base = f"/api/sessions/{sid}/report"
        expected = build_report_data(self.app.state.store, sid)
        response = self.client.get(base + "/stream", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        events = [json.loads(line) for line in response.text.splitlines()]
        progress = [e for e in events if e["type"] == "progress"]
        self.assertEqual({e["stage"] for e in progress}, {"waiting", "cache", "prepare", "timeline",
                         "process", "system", "statistics", "active_statistics", "assemble",
                         "render", "compress", "save", "complete"})
        for stage, count in (("system", 1), ("process", 2)):
            ticks = [e for e in progress if e["stage"] == stage]
            self.assertEqual(ticks[0]["completed"], 0)
            self.assertEqual(ticks[-1]["completed"], count)
            self.assertTrue(all(e["total"] == count for e in ticks))
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual(events[-1]["data"], base)
        self.assertTrue(all(len(line) < 2048 for line in response.text.splitlines()))
        document = self.client.get(base, headers=self.headers).text
        self.assert_report(document)
        self.assertEqual(build_report_data(self.app.state.store, sid, progress=lambda e: None), expected)
        with patch("perf_report.build_report_data", side_effect=AssertionError("缓存不应重复计算")):
            cached = self.client.get(base + "/stream", headers=self.headers)
            cached_events = [json.loads(line) for line in cached.text.splitlines()]
            self.assertEqual([e["stage"] for e in cached_events if e["type"] == "progress"],
                             ["waiting", "cache", "read_cache", "complete"])
            self.assertEqual(cached_events[-1]["data"], base)
            download = self.client.get(base, headers=self.headers)
            self.assertEqual(download.text, document)
            self.assertIn("sandbox allow-scripts", download.headers["content-security-policy"])
        self.assertEqual(self.client.get(base + "/stream").status_code, 403)
        missing = self.client.get("/api/sessions/missing/report/stream", headers=self.headers)
        self.assertIn("不存在", json.loads(missing.text.splitlines()[-1])["message"])

    def test_large_report_stream_does_not_serialize_html(self):
        from unittest.mock import patch
        sid = self.upload().json()["id"]
        base = f"/api/sessions/{sid}/report"
        document = "报告正文\\\"\n" * 200_000
        with patch("perf_api.render_report", return_value=document) as render:
            response = self.client.get(base + "/stream", headers=self.headers)
        self.assertEqual(render.call_count, 1)
        self.assertLess(len(response.content), 2048)
        self.assertEqual(json.loads(response.text.splitlines()[-1]), dict(type="result", data=base))

    def test_report_blob_loading_and_stream_cleanup(self):
        root = Path(__file__).parent
        script = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const root = ROOT;
const ts = require(root + '/frontend/node_modules/typescript');
const compile = source => ts.transpileModule(source, {compilerOptions: {
  target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX
}}).outputText;
(async () => {
  const source = fs.readFileSync(root + '/frontend/src/Dashboard.tsx', 'utf8');
  const functions = source.slice(source.indexOf('async function loadReport('), source.indexOf('function InteractiveReport('));
  let calls = 0, created = 0, released = [];
  const blob = new Blob(['报告正文'], {type: 'text/html'});
  const urls = {createObjectURL(value) { assert.equal(value, blob); created++; return 'blob:report'; },
    revokeObjectURL(value) { released.push(value); }};
  let response = {headers: new Headers({'Content-Type': 'text/html; charset=utf-8'}),
    blob: async () => blob, text() { throw Error('must not decode HTML'); }};
  const datesSource = fs.readFileSync(root + '/frontend/src/ReportDates.tsx', 'utf8');
  const dateExports= {};
  new Function('require', 'exports', compile(datesSource))(() => ({}), dateExports);
  const {loadReport, releaseReport} = new Function('apiResponse', 'URL', 'assertReportPath', compile(functions) +
    '\nreturn {loadReport, releaseReport};')(async () => { calls++; return response; }, urls, dateExports.assertReportPath);
  const path = '/api/sessions/' + 'a'.repeat(32) + '/report';
  const controller = new AbortController();
  assert.equal(await loadReport(path, controller.signal), 'blob:report');
  releaseReport('blob:report');
  assert.deepEqual(released, ['blob:report']);
  for (const style of ['default', 'compact']) {
    assert.equal(await loadReport(path + '?style=' + style, controller.signal), 'blob:report');
  }
  for (const invalid of ['https://example.com/report', '//example.com', '<html>', '', null,
    path + '?style=unknown', path + '?style=compact&redirect=https://example.com',
    path + '?style=compact#fragment', path + '?style=compact&style=default',
    path + '?style=COMPACT', path + '/../../token']) {
    await assert.rejects(() => loadReport(invalid, controller.signal));
  }
  assert.equal(calls, 3);
  response = {headers: new Headers({'Content-Type': 'application/json'})};
  await assert.rejects(() => loadReport(path, controller.signal), /格式/);
  response = {headers: new Headers({'Content-Type': 'text/html'}), blob: async () => new Blob([])};
  await assert.rejects(() => loadReport(path, controller.signal), /空报告/);
  response.blob = async () => { controller.abort(); return blob; };
  await assert.rejects(() => loadReport(path, controller.signal));
  assert.equal(created, 3);
  assert.ok(!source.includes('srcDoc={'));
  assert.ok(source.includes('sandbox="allow-scripts"'));

  const apiSource = fs.readFileSync(root + '/frontend/src/api.ts', 'utf8');
  let effect, cleanup, state;
  const react = {useRef: () => ({current: null}), useState: initial => {
    state = initial; return [state, update => {state = typeof update === 'function' ? update(state) : update;}];
  }, useEffect: fn => {effect = fn;}};
  const exports = {};
  new Function('require', 'exports', compile(apiSource))(() => react, exports);
  const originalFetch = global.fetch;
  global.fetch = async url => url === '/api/token' ? Response.json({token: 'test'}) :
    new Response(JSON.stringify({type: 'result', data: path}) + '\n');
  const wait = () => new Promise(resolve => setTimeout(resolve, 10));
  try {
    let finish, started = false;
    released = [];
    const resolve = () => {started = true; return new Promise(done => {finish = done;});};
    const result = exports.useAnalysisStream('/stream', 0, resolve, releaseReport);
    cleanup = effect();
    while (!started) await wait();
    result.cancel();
    finish('blob:cancelled');
    await wait();
    assert.equal(state.cancelled, true);
    assert.equal(state.data, undefined);
    assert.deepEqual(released, ['blob:cancelled']);
    cleanup();
    exports.useAnalysisStream('/stream', 1, async () => 'blob:success', releaseReport);
    cleanup = effect();
    while (state.data === undefined) await wait();
    assert.equal(state.data, 'blob:success');
    cleanup(); cleanup = null;
    assert.deepEqual(released, ['blob:cancelled', 'blob:success']);
  } finally {cleanup?.(); global.fetch = originalFetch;}
})().catch(error => {console.error(error); process.exitCode = 1;});
'''.replace("ROOT", json.dumps(str(root)))
        self.run_report_script(script)

    def test_report_cancellation_preserves_cache_and_releases_lock(self):
        import sqlite3
        import threading
        from concurrent.futures import CancelledError
        from unittest.mock import patch
        from perf_report import _REPORT_LOCKS, render_report
        sid = self.upload().json()["id"]
        store = self.app.state.store
        stopped = threading.Event()
        for stage in ("prepare", "process", "system", "render", "save"):
            stopped.clear()
            def progress(event):
                if event["stage"] == stage:
                    stopped.set()
            with self.assertRaises((CancelledError, sqlite3.OperationalError)):
                render_report(store, sid, progress=progress, cancelled=stopped.is_set)
            with store.connect() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM report_cache WHERE session=?", (sid,)).fetchone())
        stopped.clear()
        def long_sort(db, scopes):
            stopped.set()
            db.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<1000000) SELECT SUM(x) FROM n").fetchone()
        with patch("perf_report_data._statistics", long_sort), self.assertRaises(sqlite3.OperationalError):
            # A prior cancelled render may have persisted report_data_cache; clear it so _statistics runs.
            with store.connect() as db:
                db.execute("DELETE FROM report_data_cache WHERE session=?", (sid,))
            render_report(store, sid, cancelled=stopped.is_set)
        stopped.clear()
        lock = _REPORT_LOCKS[hash((str(store.path.resolve()), sid)) % len(_REPORT_LOCKS)]
        lock.acquire()
        try:
            with self.assertRaises(CancelledError):
                render_report(store, sid, progress=lambda e: stopped.set(), cancelled=stopped.is_set)
        finally:
            lock.release()
        self.assert_report(render_report(store, sid))
        with store.connect() as db:
            original = bytes(db.execute("SELECT document FROM report_cache WHERE session=?", (sid,)).fetchone()[0])
        stopped.clear()
        with patch("perf_report.REPORT_CACHE_VERSION", "cancelled-version"):
            with self.assertRaises(CancelledError):
                render_report(store, sid, progress=lambda e: stopped.set() if e["stage"] == "save" else None,
                              cancelled=stopped.is_set)
        with store.connect() as db:
            self.assertEqual(bytes(db.execute("SELECT document FROM report_cache WHERE session=?", (sid,)).fetchone()[0]), original)

    def test_compare_stream_progress_and_result(self):
        a = self.upload().json()["id"]
        b = self.upload(SAMPLE.replace("42.04", "50.04")).json()["id"]
        params = dict(baseline=a, target=b, baseline_segment=0, target_segment=0)
        response = self.client.get("/api/compare/stream", params=params, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        events = [json.loads(line) for line in response.text.splitlines()]
        progress = [event for event in events if event["type"] == "progress"]
        self.assertEqual(progress[0]["stage"], "validate")
        for side in ("baseline", "target"):
            stages = [event for event in progress if event["side"] == side]
            self.assertEqual({e["stage"] for e in stages},
                             {"prepare", "timeline", "system", "process", "io", "statistics"})
            for stage, count in (("system", 1), ("process", 2)):
                ticks = [e for e in stages if e["stage"] == stage]
                self.assertEqual(ticks[0]["completed"], 0)
                self.assertEqual(ticks[-1]["completed"], count)
                self.assertTrue(all(e["total"] == count for e in ticks))
        self.assertEqual(events[-1]["type"], "result")
        expected = self.client.get("/api/compare", params=params, headers=self.headers).json()
        self.assertEqual(events[-1]["data"], expected)
        self.assertEqual(self.client.get("/api/compare/stream", params=params).status_code, 403)
        self.assertEqual(self.client.get("/api/compare/stream", params=dict(params, target_segment=-1),
                                        headers=self.headers).status_code, 422)
        for overrides, message in ((dict(target=a), "不同"), (dict(target="missing"), "不存在"),
                                   (dict(target_segment=999), "时段不存在")):
            response = self.client.get("/api/compare/stream", params=dict(params, **overrides), headers=self.headers)
            last = json.loads(response.text.splitlines()[-1])
            self.assertEqual(last["type"], "error")
            self.assertIn(message, last["message"])

    def test_compare_cancellation_in_python_and_sqlite(self):
        import sqlite3
        import threading
        from concurrent.futures import CancelledError
        from perf_compare import compare_sessions
        a = self.upload().json()["id"]
        b = self.upload(SAMPLE.replace("42.04", "50.04")).json()["id"]
        stopped = threading.Event()
        stopped.set()
        with self.assertRaises(CancelledError):
            compare_sessions(self.app.state.store, a, b, cancelled=stopped.is_set)
        # Flip cancellation just before a long SQL statement, not only at a Python checkpoint.
        stopped.clear()
        from unittest.mock import patch
        def long_sort(db, scopes):
            db.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<1000000) SELECT SUM(x) FROM n").fetchone()
        def progress(event):
            if event["stage"] == "statistics":
                stopped.set()
        with patch("perf_compare._statistics", long_sort), self.assertRaises(sqlite3.OperationalError):
            compare_sessions(self.app.state.store, a, b, progress=progress, cancelled=stopped.is_set)
        # Cancellation must not leave a persistent transaction or alter comparison values.
        self.assertEqual(compare_sessions(self.app.state.store, a, b)["baseline"]["cycles"], 1)

    def test_compare_stream_disconnect_and_concurrency(self):
        self._assert_stream_disconnect_and_concurrency(
            "/api/compare/stream", b"baseline=a&target=b", "perf_compare.compare_sessions")
        response = self.client.get("/api/compare/stream", params=dict(baseline="a", target="a"), headers=self.headers)
        self.assertIn("不同", json.loads(response.text.splitlines()[-1])["message"])

    def test_report_stream_disconnect_and_concurrency(self):
        self._assert_stream_disconnect_and_concurrency(
            "/api/sessions/missing/report/stream", b"", "perf_api.render_report")
        response = self.client.get("/api/sessions/missing/report/stream", headers=self.headers)
        self.assertIn("不存在", json.loads(response.text.splitlines()[-1])["message"])

    def _assert_stream_disconnect_and_concurrency(self, path, query, compute_target):
        import asyncio
        import threading
        import time
        from concurrent.futures import CancelledError
        from unittest.mock import patch
        finished = [threading.Event(), threading.Event()]
        workers = []
        lock = threading.Lock()

        def blocked(*args, progress, cancelled):
            with lock:
                index = len(workers)
                workers.append(threading.current_thread())
            try:
                progress(dict(side=None, stage="validate", completed=None, total=None))
                deadline = time.monotonic() + 5
                while not cancelled() and time.monotonic() < deadline:
                    time.sleep(0.01)
                if not cancelled():
                    raise RuntimeError("Client disconnect did not cancel computation")
                raise CancelledError()
            finally:
                finished[index].set()

        async def exercise():
            disconnects = [asyncio.Event() for _ in range(3)]
            ready = [asyncio.Event() for _ in range(3)]
            messages = [[] for _ in range(3)]

            async def request(index):
                async def receive():
                    await disconnects[index].wait()
                    return {"type": "http.disconnect"}

                async def send(message):
                    if message["type"] == "http.response.body" and message.get("body"):
                        messages[index].extend(json.loads(line) for line in message["body"].splitlines())
                        ready[index].set()

                scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                         "http_version": "1.1", "method": "GET", "scheme": "http",
                         "path": path, "raw_path": path.encode(),
                         "query_string": query,
                         "headers": [(b"host", b"127.0.0.1:8765"),
                                     (b"x-session-token", self.headers["X-Session-Token"].encode())],
                         "client": ("127.0.0.1", 10000 + index), "server": ("127.0.0.1", 8765)}
                await self.app(scope, receive, send)

            tasks = [asyncio.create_task(request(index)) for index in range(2)]
            try:
                await asyncio.wait_for(asyncio.gather(ready[0].wait(), ready[1].wait()), 3)
                await asyncio.wait_for(request(2), 3)
                self.assertEqual(messages[2][-1]["type"], "error")
                self.assertIn("稍后重试", messages[2][-1]["message"])
            finally:
                for event in disconnects:
                    event.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 3)
                for event in finished:
                    self.assertTrue(await asyncio.to_thread(event.wait, 3))
                for worker in workers:
                    await asyncio.to_thread(worker.join, 3)
                    self.assertFalse(worker.is_alive())
            self.assertEqual(len(workers), 2)
            self.assertTrue(all(not any(e["type"] == "result" for e in stream) for stream in messages))

        with patch(compute_target, blocked):
            asyncio.run(exercise())

    def test_end_to_end(self):
        response = self.upload()
        self.assertEqual(response.status_code, 200, response.text)
        sid = response.json()["id"]
        self.assertTrue(self.upload().json()["duplicate"])
        base = "/api/sessions/" + sid
        self.assertEqual(len(self.client.get("/api/sessions", headers=self.headers).json()), 1)
        self.assertEqual(self.client.get(base, headers=self.headers).json()["stats"]["cpu_peak"], 42.04)
        for kind, count in (("S", 1), ("P", 1), ("D", 1), ("DE", 2), ("DP", 1)):
            result = self.client.get(base + "/series", params={"kind": kind, "segment": 0}, headers=self.headers)
            self.assertEqual(result.json()["total"], count)
            stats = self.client.get(base + "/statistics", params={"kind": kind, "segment": 0}, headers=self.headers)
            self.assertEqual(stats.status_code, 200, stats.text)
            self.assertEqual(stats.json()["samples"], count)
            self.assertIn("p99", next(iter(stats.json()["metrics"].values())))
        for sort in ("cpu_p95", "cpu_p99"):
            self.assertEqual(self.client.get(base + "/processes", params={"sort": sort}, headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get(base + "/processes", headers=self.headers).status_code, 200)
        filtered = self.client.get(base + "/processes", params={"q": "ENGMODE", "with_total": True}, headers=self.headers)
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual((filtered.json()["total"], filtered.json()["all_total"]), (1, 2))
        self.assertEqual(filtered.json()["items"][0]["pid"], 5589)
        self.assertEqual(self.client.get(base + "/processes", params={"q": "x" * 257}, headers=self.headers).status_code, 422)
        report = self.client.get(base + "/report", headers=self.headers)
        self.assertEqual(report.status_code, 200)
        self.assertIn('data-chart="system-cpu"', report.text)
        self.assertIn("attachment", report.headers["content-disposition"])
        deleted = self.client.delete(base, headers=self.headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json(), {"deleted": True, "deleted_ids": [sid],
                                         "missing_ids": [], "logs_freed_bytes": 0, "warnings": []})
        self.assertEqual(self.client.get(base, headers=self.headers).status_code, 404)

    def test_reopened_analysis_uses_persistent_report_and_overview(self):
        from contextlib import contextmanager
        from fastapi.testclient import TestClient
        from unittest.mock import patch
        import sqlite3
        from perf_api import create_app

        sid = self.upload().json()["id"]
        base = "/api/sessions/" + sid
        overview = self.client.get(base, headers=self.headers)
        report = self.client.get(base + "/report", headers=self.headers)
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(report.status_code, 200)
        app = create_app(self.app.state.store.path)
        connect = app.state.store.connect

        @contextmanager
        def cached_only():
            with connect() as db:
                db.set_authorizer(lambda action, table, *_:
                                  sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == "records"
                                  else sqlite3.SQLITE_OK)
                yield db

        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            headers = {"X-Session-Token": client.get("/api/token").json()["token"]}
            with patch.object(app.state.store, "connect", cached_only), \
                    patch("perf_report.build_report_data", side_effect=AssertionError("不应重新分析")), \
                    patch("perf_report.render_document", side_effect=AssertionError("不应重新生成")):
                self.assertEqual(client.get(base, headers=headers).json(), overview.json())
                cached = client.get(base + "/report", headers=headers)
                self.assertEqual(cached.status_code, 200)
                self.assertEqual(cached.text, report.text)
                self.assertEqual(cached.headers["content-security-policy"], report.headers["content-security-policy"])
            self.assertEqual(client.delete(base, headers=headers).status_code, 200)
            self.assertEqual(client.get(base + "/report", headers=headers).status_code, 404)

    def test_security_boundary(self):
        self.assertEqual(self.client.get("/api/sessions").status_code, 403)
        for headers in ({"Host": "evil.example:8765"}, {"Origin": "https://evil.example"},
                        {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Origin": "http://localhost:5173"}):
            self.assertEqual(self.client.get("/api/token", headers=headers).status_code, 403)
        response = self.client.get("/api/token", headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("access-control-allow-origin", response.headers)

    def test_upload_validation(self):
        from unittest.mock import patch
        self.assertEqual(self.upload("garbage\n").status_code, 400)
        self.assertEqual(self.upload(title="x" * 121).status_code, 400)
        files = [("files", (f"perf.{i}.log", SAMPLE.encode())) for i in range(6)]
        self.assertEqual(self.client.post("/api/import", files=files, headers=self.headers).status_code, 400)
        with patch("perf_api.MAX_FILE_BYTES", 10):
            self.assertEqual(self.upload().status_code, 413)
        with patch("perf_api.MAX_BODY_BYTES", 10):
            self.assertEqual(self.upload().status_code, 413)
        self.assertEqual(self.client.get("/api/sessions", headers=self.headers).json(), [])

    def test_local_upload_size_boundary(self):
        from unittest.mock import patch
        from perf_api import MAX_FILE_BYTES, MAX_BODY_BYTES
        from perf_adb import MAX_FILE_BYTES as ADB_FILE_BYTES

        self.assertEqual(MAX_FILE_BYTES, 1024 ** 3)
        self.assertEqual(MAX_BODY_BYTES, 5 * MAX_FILE_BYTES + 1024 ** 2)
        self.assertEqual(ADB_FILE_BYTES, 1024 ** 3)
        # 缩小阈值验证真实 multipart 边界，不分配 GB 级测试数据。
        size = len(SAMPLE.encode())
        with patch("perf_api.MAX_FILE_BYTES", size - 1):
            response = self.upload()
            self.assertEqual(response.status_code, 413)
            self.assertIn("1 GB", response.json()["detail"])
        self.assertEqual(self.client.get("/api/sessions", headers=self.headers).json(), [])
        with patch("perf_api.MAX_FILE_BYTES", size):
            response = self.upload()
            self.assertEqual(response.status_code, 200, response.text)

    def test_report_escapes_untrusted_text(self):
        payload = '<script>alert("unsafe")</script>'
        result = self.upload(SAMPLE.replace("com.desaysv.engmode", payload), title=payload)
        report = self.client.get("/api/sessions/" + result.json()["id"] + "/report", headers=self.headers)
        self.assertNotIn(payload, report.text)
        self.assertIn("&lt;script&gt;", report.text)
        from perf_report_ui import REPORT_CSP

        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.headers["content-security-policy"], REPORT_CSP + "; sandbox allow-scripts allow-modals")
        data = self.assert_report(report.text)
        expected = capture_naming(first_ts=946684800123)["name"]
        self.assertEqual(data["session"]["name"], expected)
        self.assertNotIn(payload, data["session"]["name"])
        self.assertIn(payload, [p["name"] for p in data["processes"]])

    def test_chunked_limit_closes_files_and_releases_lock(self):
        import asyncio
        from unittest.mock import patch
        opened = []
        factory = tempfile.SpooledTemporaryFile

        def tracked_file(*args, **kwargs):
            file = factory(*args, **kwargs)
            opened.append(file)
            return file

        async def upload():
            chunks = iter([
                b'--test\r\nContent-Disposition: form-data; name="files"; filename="perf.log"\r\n\r\n',
                b'x' * 512,
            ])
            messages = []

            async def receive():
                return {"type": "http.request", "body": next(chunks), "more_body": True}

            async def send(message):
                messages.append(message)

            scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                     "method": "POST", "scheme": "http", "path": "/api/import",
                     "raw_path": b"/api/import", "query_string": b"",
                     "headers": [(b"host", b"127.0.0.1:8765"),
                                 (b"content-type", b"multipart/form-data; boundary=test"),
                                 (b"x-session-token", self.headers["X-Session-Token"].encode())],
                     "client": ("127.0.0.1", 10000), "server": ("127.0.0.1", 8765)}
            await self.app(scope, receive, send)
            return messages

        with patch("perf_api.MAX_BODY_BYTES", 256), patch("starlette.formparsers.SpooledTemporaryFile", tracked_file):
            messages = asyncio.run(upload())
        self.assertEqual(messages[0]["status"], 413)
        self.assertTrue(opened)
        self.assertTrue(all(file.closed for file in opened))
        self.assertEqual(self.app.state.store.sessions(), [])
        self.assertEqual(self.upload().status_code, 200)

    def test_import_concurrency(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        entered, release = threading.Event(), threading.Event()
        original = self.app.state.store.import_files

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("import test timed out")
            return original(*args, **kwargs)

        with patch.object(self.app.state.store, "import_files", blocked), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.upload)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.upload().status_code, 409)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).status_code, 200)

    def test_development_origin_and_restart_token(self):
        from fastapi.testclient import TestClient
        from perf_api import create_app
        app = create_app(Path(self.temp.name) / "api.sqlite3", development=True)
        with TestClient(app, base_url="http://localhost:5173") as client:
            self.assertEqual(client.get("/api/token", headers={"Origin": "http://localhost:5173"}).status_code, 200)
            self.assertEqual(client.get("/api/token", headers={"Origin": "http://evil.example"}).status_code, 403)
            self.assertEqual(client.get("/api/sessions", headers=self.headers).status_code, 403)

    def test_real_http_cli_and_static_assets(self):
        import os
        import re
        import socket
        import subprocess
        import sys
        import time
        import httpx
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "main.py", "--port", str(port), "--database",
             str(Path(self.temp.name) / "smoke.sqlite3")],
            cwd=Path(__file__).parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252:strict"})
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        root = client.get("/")
                        break
                    except httpx.ConnectError:
                        if process.poll() is not None or time.monotonic() > deadline:
                            self.fail("本地服务启动失败")
                        time.sleep(0.1)
                self.assertEqual(root.status_code, 200)
                assets = re.findall(r'(?:src|href)="(/assets/[^\"]+)"', root.text)
                self.assertTrue(assets)
                for asset in assets:
                    self.assertEqual(client.get(asset).status_code, 200)
                self.assertEqual(client.get("/api/sessions").status_code, 403)
                client.headers["X-Session-Token"] = client.get("/api/token").json()["token"]
                imported = client.post("/api/import", files={"files": ("perf.log", SAMPLE.encode())})
                self.assertEqual(imported.status_code, 200)
                base = "/api/sessions/" + imported.json()["id"]
                self.assertEqual(client.get(base).json()["stats"]["cpu_peak"], 42.04)
                for kind in ("S", "P", "D", "DE", "DP"):
                    self.assertGreater(client.get(base + "/series", params={"kind": kind}).json()["total"], 0)
                self.assertTrue(client.get(base + "/processes").json())
                report = client.get(base + "/report")
                self.assertEqual(report.status_code, 200)
                self.assertIn('data-chart="system-cpu"', report.text)
                self.assertEqual(client.delete(base).status_code, 200)
                self.assertEqual(client.get("/api/sessions").json(), [])
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def test_query_validation(self):
        sid = self.upload().json()["id"]
        base = "/api/sessions/" + sid
        for path in ("/series?kind=Z", "/series?kind=S&limit=0", "/series?kind=S&pid=999999999999999999999",
                     "/processes?sort=bad", "/processes?offset=-1", "/statistics?kind=Z",
                     "/statistics?kind=P&segment=-1", "/statistics?kind=P&pid=999999999999999999999"):
            self.assertEqual(self.client.get(base + path, headers=self.headers).status_code, 422)

