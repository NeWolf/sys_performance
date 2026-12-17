/* Offline report application. Log strings enter DOM only through textContent. */
(async () => {
  'use strict';
  async function readReportData() {
    const read = id => {
      const node = document.getElementById(id);
      if (!node) throw new Error('报告数据块缺失：' + id);
      const value = JSON.parse(node.textContent);
      node.remove?.(); // Release parsed text instead of retaining two full copies.
      return value;
    };
    const header = read('report-data');
    if (header.report_compressed === 1) {
      const count = read('report-chunk-count');
      if (!Number.isSafeInteger(count) || count < 1) throw new Error('报告数据块数量无效');
      let base64 = '';
      for (let n = 1; n <= count; n++) {
        const node = document.getElementById('report-chunk-' + n);
        if (!node) throw new Error('报告数据块缺失：report-chunk-' + n);
        base64 += node.textContent;
        node.remove?.();
      }
      // Decode base64 to bytes, then inflate raw deflate via DecompressionStream.
      const binary = atob(base64), bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
      const stream = new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate-raw'))).text();
      return JSON.parse(await stream);
    }
    if (header.report_chunks !== 1) return header;
    const count = read('report-chunk-count');
    if (!Number.isSafeInteger(count) || count < 1) throw new Error('报告数据块数量无效');
    const holder = {};
    for (let n = 1; n <= count; n++) {
      const operation = read('report-chunk-' + n);
      const [path, value, items] = operation;
      let parent = holder, key = 'data';
      for (const part of path) {
        if (!Object.hasOwn(parent, key)) throw new Error('报告数据块顺序无效');
        parent = parent[key]; key = part;
      }
      if (operation.length === 2) {
        // Define own properties so log keys cannot alter object prototypes.
        Object.defineProperty(parent, key, {value, writable:true, enumerable:true, configurable:true});
      } else if (value === 'text') {
        parent[key] += items;
      } else {
        const target = parent[key];
        if (!Array.isArray(target) || target.length !== value) throw new Error('报告数组块顺序无效');
        for (const item of items) target.push(item);
      }
    }
    return holder.data;
  }
  function decodeFullCycles(data) {
    const schema = data.full_cycle_schema || [];
    const midx = Object.fromEntries(schema.map((f, i) => [f, i]));
    const metrics = ['cpu','cpu1c','rss_kb','rd_kb','wr_kb','rchar_kb','wchar_kb'];
    for (const p of (data.processes || [])) {
      const enc = p.full_cycles;
      if (!enc || typeof enc !== 'object' || Array.isArray(enc) || !Array.isArray(enc.dc)) continue;
      // Build active rows with absolute cycle/ts.
      // dc/dt are deltas relative to the previous *active* row, starting
      // from enc.f = [first_cycle, first_ts] (the first row of the process).
      const first = enc.f || [0, 0];
      const active = [];
      let cycle = first[0], ts = first[1];
      for (let i = 0; i < enc.dc.length; i++) {
        cycle += enc.dc[i];
        ts += enc.dt[i];
        const row = new Array(schema.length);
        row[midx.cycle] = cycle;
        row[midx.ts] = ts;
        for (const f of metrics) row[midx[f]] = enc[f][i];
        row[midx.pids] = enc.dp ? enc.p[enc.dp[i]] : enc.p[0];
        row[midx.p_records] = enc.dr[i];
        active.push(row);
      }
      // Rebuild full row array, interleaving active rows and inactive ranges
      // in cycle order.  Inactive range ts is reconstructed from per-row dt
      // deltas (range[4]) starting from the previous emitted row's ts.
      const rows = [];
      const ranges = enc.ir || [];
      let ai = 0; // active index
      let prevTs = first[1];
      for (let ri = 0; ri < ranges.length; ri++) {
        const range = ranges[ri];
        // Add active rows before this range.
        const nextCycle = range[0];
        while (ai < active.length && active[ai][midx.cycle] < nextCycle) {
          rows.push(active[ai]);
          prevTs = active[ai][midx.ts];
          ai++;
        }
        const [start, count] = range;
        // range[2] is the pid_table index for this inactive range.
        const rngPids = range.length > 2 && range[2] < enc.p.length ? enc.p[range[2]] : enc.p[0];
        // range[4] holds per-row ts deltas for this inactive range.
        const rngDt = range.length > 4 ? range[4] : null;
        const rngDr = range.length > 3 ? range[3] : null;
        let t = prevTs;
        for (let k = 0; k < count; k++) {
          const c = start + k;
          if (rngDt && k < rngDt.length) t += rngDt[k];
          const row = new Array(schema.length);
          row[midx.cycle] = c;
          row[midx.ts] = t;
          for (const f of metrics) row[midx[f]] = null;
          row[midx.pids] = rngPids;
          row[midx.p_records] = rngDr && k < rngDr.length ? rngDr[k] : 0;
          rows.push(row);
        }
        prevTs = t;
      }
      while (ai < active.length) rows.push(active[ai++]);
      p.full_cycles = rows;
      p.full_cycles_encoded = false;
    }
    data.full_cycles_encoded = false;
  }
  function decodeSystemData(data) {
    const metricFields = ['cpu_total','cpu_user','cpu_sys','cpu_iow','cpu_irq','cpu_idle',
      'mem_total_mb','mem_avail_mb','mem_free_mb','mem_used_mb','mem_percent',
      'cpu_single_core','cpu_user_single_core','cpu_sys_single_core','cpu_irq_single_core','cpu_iow_single_core',
      'cpu_idle_single_core','cpu_capacity'];
    function decodePoints(enc) {
      if (!enc || typeof enc !== 'object' || Array.isArray(enc) || !Array.isArray(enc.dc)) return null;
      const points = [];
      let cycle = 0, ts = 0;
      const segment = enc.sg;
      const sgl = enc.sgl;  // per-point segment list when segment varies
      const extras = {};
      for (const k of ['cpu_platform', 'cpu_detection']) if (k in enc) extras[k] = enc[k];
      for (let i = 0; i < enc.dc.length; i++) {
        cycle += enc.dc[i];
        ts += enc.dt[i];
        const p = {cycle, ts, record_id: enc.rid[i], _pre_rounded: true};
        if (sgl) p.segment = sgl[i];
        else if (segment !== undefined) p.segment = segment;
        Object.assign(p, extras);
        for (const f of metricFields) p[f] = enc[f][i];
        points.push(p);
      }
      return points;
    }
    function decodeTimeline(enc) {
      if (!enc || typeof enc !== 'object' || Array.isArray(enc) || !Array.isArray(enc.dc)) return null;
      const timeline = [];
      let cycle = 0, ts = 0;
      for (let i = 0; i < enc.dc.length; i++) {
        cycle += enc.dc[i];
        ts += enc.dt[i];
        const e = {record_id: enc.rid[i], cycle, ts,
          cpu_total: enc.cpu_total[i], cpu_single_core: enc.cpu_single_core[i],
          cpu_capacity: enc.cpu_capacity[i],
          cpu_user_single_core: enc.cpu_user_single_core[i],
          cpu_sys_single_core: enc.cpu_sys_single_core[i],
          cpu_irq_single_core: enc.cpu_irq_single_core[i],
          cpu_iow_single_core: enc.cpu_iow_single_core[i],
          peak_comparable: enc.pk ? enc.pk[i] : false};
        const pi = enc.pi[i];
        if (pi >= 0) e.processes = enc.pt[pi];
        timeline.push(e);
      }
      return timeline;
    }
    function decodeAxis(enc) {
      if (!enc || typeof enc !== 'object' || Array.isArray(enc) || !Array.isArray(enc.dc)) return null;
      const axis = [];
      let cycle = 0, ts = 0;
      for (let i = 0; i < enc.dc.length; i++) {
        cycle += enc.dc[i];
        ts += enc.dt[i];
        axis.push([cycle, ts]);
      }
      return axis;
    }
    for (const system of (data.systems || [])) {
      if (system.full_points_encoded) {
        const points = decodePoints(system.full_points);
        if (points) { system.full_points = points; system.full_points_encoded = false; }
      }
      const exceed = system.cpu_exceedances;
      if (exceed && exceed.timeline_encoded) {
        const timeline = decodeTimeline(exceed.timeline);
        if (timeline) { exceed.timeline = timeline; exceed.timeline_encoded = false; }
      }
      if (system.cycle_axis_encoded) {
        const axis = decodeAxis(system.cycle_axis);
        if (axis) { system.cycle_axis = axis; system.cycle_axis_encoded = false; }
      }
    }
    const ms = data.merged_system;
    if (ms) {
      if (ms.full_points_encoded) {
        const points = decodePoints(ms.full_points);
        if (points) { ms.full_points = points; ms.full_points_encoded = false; }
      }
      const msExceed = ms.cpu_exceedances;
      if (msExceed && msExceed.timeline_encoded) {
        const timeline = decodeTimeline(msExceed.timeline);
        if (timeline) { msExceed.timeline = timeline; msExceed.timeline_encoded = false; }
      }
      if (ms.cycle_axis_encoded) {
        const axis = decodeAxis(ms.cycle_axis);
        if (axis) { ms.cycle_axis = axis; ms.cycle_axis_encoded = false; }
      }
    }
  }
  const data = await readReportData();
  // Decode compact full_cycles encoding back to row arrays.
  if (data.full_cycles_encoded) decodeFullCycles(data);
  // Decode compact system data (full_points, timeline, cycle_axis) back to original format.
  decodeSystemData(data);
  const topCycles = data.session?.summary?.source_format === 'top';
  document.documentElement.classList.add('js-enabled');
  // Focus table module visibility is handled independently in setupFocusTable
  // via data-module attributes on tbody elements (generated server-side).
  const g = typeof globalThis !== 'undefined' ? globalThis : this;
  const valid = v => typeof v === 'number' && Number.isFinite(v);
  // Decimal fractions avoid binary floating-point ties, including negative HALF_UP.
  function decimalFraction(value) {
    const [coefficient, exponent='0'] = String(value).toLowerCase().split('e');
    const places = (coefficient.split('.')[1] || '').length - Number(exponent);
    const numerator = BigInt(coefficient.replace('.', ''));
    return places > 0 ? [numerator, 10n ** BigInt(places)] : [numerator * 10n ** BigInt(-places), 1n];
  }
  function roundedRatio(n, d) {
    if (d < 0n) { n = -n; d = -d; }
    const sign = n < 0n ? -1n : 1n, magnitude = n < 0n ? -n : n;
    return sign * (magnitude / d + (magnitude % d * 2n >= d ? 1n : 0n));
  }
  const fromCents = cents => {
    const magnitude = cents < 0n ? -cents : cents;
    const value = Number((cents < 0n ? '-' : '') + magnitude / 100n + '.' + String(magnitude % 100n).padStart(2,'0'));
    return valid(value) ? (value === 0 ? 0 : value) : null;
  };
  const centsOf = value => {
    const [n,d] = decimalFraction(value);
    return roundedRatio(n * 100n,d);
  };
  const roundMetric = value => valid(value) ? fromCents(centsOf(value)) : null;
  function scaleMetric(value, multiplier=1, divisor=1) {
    if (!valid(value) || !valid(multiplier) || !valid(divisor)) return null;
    const numerator = centsOf(value) * centsOf(multiplier), denominator = centsOf(divisor);
    return denominator === 0n ? null : fromCents(roundedRatio(numerator, denominator));
  }
  function sum(values) {
    const numbers = values.filter(valid);
    return numbers.length ? fromCents(numbers.reduce((total,value) => total + centsOf(value),0n)) : null;
  }
  const fmt = v => valid(v) ? (roundMetric(v) === 0 ? '0' : roundMetric(v).toLocaleString('zh-CN', {minimumFractionDigits:2, maximumFractionDigits:2})) : '—';
  const fmtCount = v => valid(v) ? v.toLocaleString('zh-CN', {maximumFractionDigits:0}) : '—';
  function fmtIO(value, perCycle=false) {
    const input = roundMetric(value);
    if (input == null) return '—';
    if (input === 0) return '0';
    const units = ['KB','MB','GB','TB','PB'];
    let index = 0;
    while (Math.abs(input) >= 1024 ** (index + 1) && index < units.length - 1) index++;
    return fmt(scaleMetric(input,1,1024 ** index)) + ' ' + units[index];
  }
  const unitText = (value, unit) => /KB/.test(unit) ? fmtIO(value,unit.includes('周期')) : fmt(value) + ' ' + unit;
  function pidLabel(p) {
    const pids = [...new Set(p.pids || [])];
    if (pids.length <= 3) return pids.join(', ') || '—';
    return 'PID变化' + (Number.isInteger(p.pid_changes) ? p.pid_changes : '未知') + '次';
  }
  const processLabel = p => p.memberIds ? p.name : p.name + ' · ' + (new Set(p.pids || []).size > 3 ? '' : 'PID ') + pidLabel(p);
  function metric(p, field, key) {
    return roundMetric((field === 'rss_kb' || field === 'rss_mb' ? p?.display_metrics?.rss_mb : p?.metrics?.[field])?.[key]);
  }
  const fields = data.process_fields;
  const index = Object.fromEntries(data.full_cycle_schema.map((f, i) => [f, i]));
  const axisIndex = Object.fromEntries(data.cycle_axis_schema.map((f, i) => [f, i]));
  const io = ['rd_kb', 'wr_kb', 'rchar_kb', 'wchar_kb'];
  const ioColors = ['#ff6b6b','#fbbf24','#34d399','#38bdf8'];
  const labels = {cpu1c:'CPU', cpu_total:'CPU 总占用', cpu_idle:'空闲', cpu_user:'用户态占用', cpu_sys:'内核态占用', cpu_irq:'irq+softirq 占用', cpu_iow:'iowait 占用', rss_kb:'内存', rd_kb:'物理读', wr_kb:'物理写', rchar_kb:'逻辑读', wchar_kb:'逻辑写', mem_used_mb:'已使用内存', mem_free_mb:'空闲内存', mem_avail_mb:'空闲内存', mem_total_mb:'总内存', mem_percent:'内存使用率'};
  const fullTimeLabel = value => {
    const date = new Date(value);
    if (!valid(value) || !Number.isFinite(date.getTime())) return '—';
    const pad = n => String(n).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth()+1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  };
  const timeLabel = value => {
    const label = fullTimeLabel(value);
    return label === '—' ? label : label.slice(11);
  };
  const palette = ['#a78bfa','#38bdf8','#34d399','#fbbf24','#fb7185','#c084fc','#22d3ee','#fb923c'];
  const instances = new Map();
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  function sample(points) {
    return points;
  }
  function markRuns(points, fs) {
    const runs = Object.fromEntries(fs.map(f => [f, 0]));
    const seen = new Set(), duplicates = new Set();
    if (topCycles) for (const p of points) {
      const key = JSON.stringify([p.segment,p.cycle]);
      if (seen.has(key)) duplicates.add(key);
      seen.add(key);
    }
    let prev = null;
    for (const p of points) {
      if (topCycles) p._cycleConflict = duplicates.has(JSON.stringify([p.segment,p.cycle]));
      for (const f of fs) {
        if (!prev || p.segment !== prev.segment ||
            p.cycle !== prev.cycle + 1 ||
            !valid(p.ts) || !valid(prev.ts) || (topCycles ? p.ts < prev.ts : p.ts <= prev.ts) ||
            (topCycles && (duplicates.has(JSON.stringify([p.segment,p.cycle])) ||
              duplicates.has(JSON.stringify([prev.segment,prev.cycle])) ||
              !Number.isInteger(p.cycle) || !Number.isInteger(prev.cycle) ||
              (Object.hasOwn(p,'pids') && (!Array.isArray(p.pids) || !Array.isArray(prev.pids) ||
                !p.pids.length || !prev.pids.length || p.pids.some(pid => pid == null) ||
                prev.pids.some(pid => pid == null) ||
                JSON.stringify([...p.pids].sort()) !== JSON.stringify([...prev.pids].sort()))))) ||
            !valid(p[f]) || !valid(prev[f])) runs[f]++;
        p['_run_' + f] = runs[f];
      }
      prev = p;
    }
    return points;
  }
  const segmentOffsets = () => new Map((data.merged_segment_offsets || []).map(([seg, off]) => [seg, off]));
  const hasFullCycles = p => Array.isArray(p.full_cycles) && p.full_cycles.length > 0;
  function fullPoints(p) {
    // Copy aggregate points: cumulative IO and run marking must not mutate the saved group.
    if (p.memberIds) return p.series.points.map(point => ({...point}));
    const off = data.merged_system && !p.merged_process ? (segmentOffsets().get(p.segment) || 0) : 0;
    return p.full_cycles.map(row => ({segment:p.segment,
      cycle:row[index.cycle] + off, ts:row[index.ts],
      ...(topCycles ? {pids:row[index.pids]} : {}),
      ...Object.fromEntries(fields.map(f => [f,roundMetric(row[index[f]])])),
      rss_mb:scaleMetric(row[index.rss_kb],1,1024)
    }));
  }
  function cumulative(p, fs) {
    const totals = Object.fromEntries(fs.map(f => [f, 0]));
    const points = fullPoints(p);
    for (const point of points) for (const f of fs) {
      if (valid(point[f])) { totals[f] = sum([totals[f],point[f]]); point[f] = totals[f]; }
      else point[f] = null;
    }
    return sample(markRuns(points, fs));
  }
  function lineSeries(points, field, name, color, divisor=1, yAxisIndex=0, full=false, connectNulls=false) {
    if (field === 'rss_kb') {
      points = points.map(p => ({...p, rss_mb:Object.hasOwn(p,'rss_mb') ? p.rss_mb : scaleMetric(p.rss_kb,1,1024),
        _run_rss_mb:p._run_rss_mb ?? p._run_rss_kb}));
      field = 'rss_mb'; divisor = 1;
    }
    // Full Top samples must not inherit time-mode runs from Python sampling.
    if (topCycles) points = markRuns(points.map(p => ({...p})),[field]);
    const cycleConflicts = topCycles ? points.filter(p => p._cycleConflict).map(p => p.cycle) : [];
    const groups = [];
    let previous = null, group = null;
    for (const p of (full ? points : sample(points))) {
      const run = p['_run_' + field];
      const connected = previous && p.segment === previous.segment && run != null &&
        run === previous['_run_' + field] && valid(p.ts) && valid(previous.ts) &&
        (topCycles ? p.ts >= previous.ts : p.ts > previous.ts);
      if (!valid(p.ts) || (topCycles && !Number.isInteger(p.cycle))) {
        previous = null; group = null; continue;
      }
      if (!valid(p[field])) {
        // connectNulls: skip null values without breaking the line.
        if (!connectNulls) { previous = null; group = null; }
        continue;
      }
      if (!group || !(connectNulls ? previous && p.segment === previous.segment &&
        (topCycles ? p.ts >= previous.ts : p.ts > previous.ts) : connected)) {
        group = {name, type:'line', data:[], showSymbol:false, connectNulls,
          yAxisIndex, lineStyle:{width:1.5, color}, itemStyle:{color}, emphasis:{disabled:true},
          animation:false, sampling:'lttb', progressive:500, ...(topCycles ? {cycleConflicts} : {})};
        groups.push(group);
      }
      group.data.push(topCycles? [p.cycle, scaleMetric(p[field],1,divisor), p.ts]
        : full ? [p.ts, scaleMetric(p[field],1,divisor), p.cycle] : [p.ts, scaleMetric(p[field],1,divisor)]);
      previous = p;
    }
    return groups;
  }
  function overviewSeries(points, field, metric, color, unit, references=false) {
    const series = lineSeries(points, field, labels[field] || field, color, 1, 0, false, field.startsWith('mem_'));
    if (field === 'cpu_total' || field === 'mem_used_mb') {
      series.forEach(item => { item.lineStyle.width = 2; item.z = 5; });
    }
    if (references && series.length) {
      series[0].markLine = {silent:true, symbol:'none', animation:false,
        lineStyle:{type:'dashed',width:1},
        data:['p95','p99'].filter(key => valid(metric?.[key])).map((key, i) => ({
          name:labels[field] + ' ' + key.toUpperCase(), yAxis:roundMetric(metric[key]),
          lineStyle:{color:field === 'cpu_total' ? ['#ffd93d','#f472b6'][i] : color},
          label:{show:true,position:i ? 'insideEndTop' : 'insideStartTop',
            formatter:labels[field] + ' ' + key.toUpperCase() + ': ' + fmt(metric[key]) + ' ' + unit,
            color:field === 'cpu_total' ? ['#ffd93d','#f472b6'][i] : color}
        }))};
    }
    return series;
  }
  // Gap annotation for merged sessions: compute segment boundary indices/coordinates.
  // Returns null when there is no gap to annotate.
  function gapInfo(system) {
    const gaps = data.merged_times?.gaps;
    if (!gaps?.length || system.segment != null) return null;
    // Segment boundaries in the merged cycle_axis and timeline:
    // each system contributes len(cycle_axis) axis entries and len(timeline) timeline entries.
    const axisBounds = [], timelineBounds = [];
    let axisOffset = 0, timelineOffset = 0;
    for (const s of data.systems) {
      axisBounds.push({segment:s.segment, start:axisOffset, end:axisOffset + s.cycle_axis.length});
      const tl = s.cpu_exceedances?.timeline?.length || 0;
      timelineBounds.push({segment:s.segment, start:timelineOffset, end:timelineOffset + tl});
      axisOffset += s.cycle_axis.length;
      timelineOffset += tl;
    }
    const findAxis = seg => axisBounds.find(b => b.segment === seg);
    const findTimeline = seg => timelineBounds.find(b => b.segment === seg);
    // For value (cycle) axis: gap between last cycle of prev segment and first cycle of next.
    const axisMarks = [];
    const timelineMarks = [];
    const timeMarks = [];
    const fmtGap = ms => {
      const seconds = ms / 1000;
      if (seconds < 60) return '间隔 ' + fmt(seconds) + ' 秒';
      if (seconds < 3600) return '间隔 ' + fmt(seconds / 60) + ' 分钟';
      return '间隔 ' + fmt(seconds / 3600) + ' 小时';
    };
    for (const gap of gaps) {
      const prevAxis = findAxis(gap.after), nextAxis = findAxis(gap.before);
      if (prevAxis && nextAxis) {
        const prevLast = system.cycle_axis[prevAxis.end - 1];
        const nextFirst = system.cycle_axis[nextAxis.start];
        if (prevLast && nextFirst) {
          axisMarks.push([{xAxis:prevLast[axisIndex.cycle], itemStyle:{color:'#fbbf2412',borderColor:'#fbbf2444',borderWidth:1,borderType:'dashed'}},
            {xAxis:nextFirst[axisIndex.cycle]}]);
        }
        if (valid(prevLast?.[axisIndex.ts]) && valid(nextFirst?.[axisIndex.ts])) {
          timeMarks.push([{xAxis:prevLast[axisIndex.ts], itemStyle:{color:'#fbbf2412',borderColor:'#fbbf2444',borderWidth:1,borderType:'dashed'}},
            {xAxis:nextFirst[axisIndex.ts]}]);
        }
      }
      const prevTl = findTimeline(gap.after), nextTl = findTimeline(gap.before);
      if (prevTl && nextTl) {
        // Category axis: markLine between the two segment boundaries.
        const gapIndex = prevTl.end; // index in merged timeline where gap occurs (between end-1 and end)
        timelineMarks.push(String(gapIndex));
      }
    }
    return {axisMarks, timelineMarks, timeMarks, fmtGap, gaps};
  }
  // Attach gap markArea to the first series of an option for value/time axis charts.
  function applyGapMarks(option, info, axisMode) {
    if (!info) return;
    const marks = axisMode === 'time' ? info.timeMarks : info.axisMarks;
    if (!marks?.length) return;
    const first = (option.series || []).find(s => s.type === 'line');
    if (first) {
      first.markArea = {silent:true, label:{show:false}, data:marks};
    }
  }
  function systemPoints(system) {
    return markRuns((system.full_points || system.series.points).map(point => {
      const p = {...point,segment:system.segment};
      for (const f of data.system_fields) {
        const source = f === 'cpu_total' ? 'cpu_single_core' : f + '_single_core';
        p[f] = roundMetric(f.startsWith('cpu') && Object.hasOwn(point,source) ? point[source] : point[f]);
      }
      p.cpu_single_core = Object.hasOwn(point,'cpu_single_core') ? roundMetric(point.cpu_single_core) : p.cpu_total;
      // sysmonitor's first cycle often reports all-zero CPU (no complete sample yet);
      // treat it as missing so charts break the line instead of showing 0% + max idle.
      if (p.cpu_total === 0 && p.cpu_user === 0 && p.cpu_sys === 0) {
        for (const f of ['cpu_total','cpu_user','cpu_sys','cpu_iow','cpu_irq','cpu_idle','cpu_single_core']) p[f] = null;
      }
      return p;
    }), [...data.system_fields,'cpu_single_core']);
  }
  function overviewOptions(system, gapInfo) {
    const points = systemPoints(system);
    const cpuFields = data.system_fields.filter(f => f.startsWith('cpu'));
    const legend = (fs, primary) => ({type:'scroll',top:0,
      textStyle:{color:'#cbd5e1'},pageTextStyle:{color:'#cbd5e1'},
      data:fs.map(f => labels[f]),
      selected:Object.fromEntries(fs.map(f => [labels[f], f === primary]))});
    const statistics = f => system.full_points ? exactStats(points,f) : system.metrics?.[f];
    const cpuSeries = cpuFields.flatMap((f,i) => overviewSeries(points,f,statistics(f),
      f === 'cpu_total' ? '#ff6b6b' : palette[i%palette.length], '%', f === 'cpu_total'));
    const memFields = ['mem_used_mb', data.system_fields.includes('mem_free_mb') ? 'mem_free_mb' : 'mem_avail_mb'];
    const memSeries = memFields.flatMap((f,i) => overviewSeries(points,f,statistics(f),palette[i%palette.length],'MB',true));
    if (gapInfo) {
      for (const series of [...cpuSeries, ...memSeries]) {
        if (series.length) { series[0].markArea = {silent:true, label:{show:false}, data:gapInfo.axisMarks}; break; }
      }
    }
    return {
      cpu:{series:cpuSeries,legend:legend(cpuFields,'cpu_total'),
        yAxis:{type:'value',name:'单核 %',min:0,splitLine:{lineStyle:{color:'#334155'}}},
        title:cpuSeries.length ? undefined : {text:'暂无有效CPU数据',left:'center',top:'center',textStyle:{color:'#94a3b8',fontSize:14}}},
      memory:{series:memSeries,legend:legend(memFields,'mem_used_mb'),
        yAxis:{type:'value',min:0,splitLine:{lineStyle:{color:'#334155'}}},
        title:memSeries.length ? undefined : {text:'暂无有效内存数据',left:'center',top:'center',textStyle:{color:'#94a3b8',fontSize:14}}}
    };
  }
  const observer = typeof IntersectionObserver === 'function' ? new IntersectionObserver(entries => {
    for (const entry of entries) if (entry.isIntersecting) {
      const state = instances.get(entry.target);
      if (state && !state.chart) activate(entry.target, state);
      observer.unobserve(entry.target);
    }
  }, {rootMargin:'300px'}) : null;
  function activate(node, state) {
    if (!node.getClientRects().length || node.clientWidth === 0 || node.clientHeight === 0) return;
    state.chart = echarts.init(node, null, {renderer:'canvas'});
    state.chart.setOption(state.option, true);
    node.dataset.ready = 'true';
  }
  function draw(node, option) {
    if (!node) return;
    const cycleAxis = topCycles && !option.xAxis;
    const cycleSamples = new Map(), cycleTimes = new Map();
    if (cycleAxis) for (const series of option.series || []) {
      if (!cycleSamples.has(series.name)) cycleSamples.set(series.name,new Map());
      const samples = cycleSamples.get(series.name);
      for (const cycle of series.cycleConflicts || []) samples.set(cycle,null);
      for (const point of series.data || []) {
        if (!Number.isInteger(point?.[0])) continue;
        samples.set(point[0],samples.has(point[0]) ? null : point);
        const ts = valid(point[2]) ? point[2] : null;
        cycleTimes.set(point[0],cycleTimes.has(point[0]) && cycleTimes.get(point[0]) !== ts ? null : ts);
      }
    }
    // Coordinates remain exact cycles: never interpolate timestamps or merge same-second samples.
    const cycleTimeLabel = value => {
      const ts = cycleTimes.get(Number(value));
      return valid(ts) ? timeLabel(ts) : '';
    };
    const cyclePointerLabel = value => {
      const cycle = Number(value), ts = cycleTimes.get(cycle);
      return Number.isInteger(cycle) ? (valid(ts) ? fullTimeLabel(ts) : '原始时间不唯一或缺失') + ' · 周期 ' + fmtCount(cycle) : '';
    };
    option = {backgroundColor:'transparent', color:palette, textStyle:{color:'#cbd5e1'}, animation:false,
      tooltip:{trigger:'axis', renderMode:'richText', confine:true,
        ...(cycleAxis ? {formatter:params => {
          const cycle = Number(params[0]?.axisValue);
          if (!Number.isInteger(cycle)) return '';
          const names = [...new Set(params.map(p => p.seriesName))];
          return ['周期 ' + fmtCount(cycle), ...names.flatMap(name => {
            const point = cycleSamples.get(name)?.get(cycle);
            return point && valid(point[1]) && valid(point[2]) ? [name + '：' + fmt(point[1]) +
              ' · 原始时间 ' + fullTimeLabel(point[2])] : [];
          })].join('\n');
        }} : {})},
      legend:{type:'scroll', top:0, textStyle:{color:'#cbd5e1'}, pageTextStyle:{color:'#cbd5e1'}},
      grid:{left:65,right:45,top:65,bottom:65,containLabel:true},
      xAxis:topCycles ? {type:'value',name:'真实时间（本机，按周期等距）',nameLocation:'middle',nameGap:30,minInterval:1,scale:true,
        axisLabel:{formatter:cycleTimeLabel,hideOverlap:true},
        axisPointer:{label:{formatter:params => cyclePointerLabel(params.value)}},splitLine:{show:false}}
        : {type:'time', axisLabel:{formatter:timeLabel,hideOverlap:true},
          axisPointer:{label:{formatter:params => fullTimeLabel(params.value)}}, splitLine:{show:false}},
      yAxis:{type:'value', splitLine:{lineStyle:{color:'rgba(148,163,184,.12)'}}},
      // An inside controller still cancels canvas wheel events with wheel zoom disabled.
      // Keep only the slider so native page/table scrolling remains available everywhere.
      dataZoom:[{type:'slider',filterMode:'none',bottom:8,height:18,borderColor:'#475569',textStyle:{color:'#94a3b8'},labelFormatter:cycleAxis ? cycleTimeLabel : timeLabel}],
      ...option};
    const axes = axis => (Array.isArray(axis) ? axis : [axis]).filter(Boolean);
    for (const axis of [...axes(option.xAxis),...axes(option.yAxis)]) {
      if (axis.type !== 'value') continue;
      const ioUnit = /KB/.test(axis.name || '') ? axis.name : null;
      const formatter = ioUnit ? value => fmtIO(value,ioUnit.includes('周期'))
        : axis.minInterval === 1 && axis.name === '有效样本数' ? fmtCount : fmt;
      if (ioUnit) {
        axis.name = '';
        option.tooltip = {valueFormatter:formatter,...option.tooltip};
      }
      axis.axisLabel = {formatter,...axis.axisLabel};
      axis.axisPointer = {label:{formatter:params => formatter(Number(params.value))},...axis.axisPointer};
    }
    let tooltipAnchor;
    option.tooltip = {valueFormatter:fmt, enterable:true, hideDelay:1000, transitionDuration:0,
      position(point, params, dom, rect, size) {
        const gap = 12, [w,h] = size.contentSize, [width,height] = size.viewSize;
        const key = [width,height,w,h].join(',');
        // Pause only when approaching the card, leaving a bridge across the pointer gap.
        if (tooltipAnchor?.key === key && point[0] >= tooltipAnchor.x - 10 && point[0] <= tooltipAnchor.x + w + 10
            && point[1] >= tooltipAnchor.y && point[1] <= tooltipAnchor.y + h) return [tooltipAnchor.x,tooltipAnchor.y];
        let x = point[0] + gap;
        if (x + w > width - gap) x = point[0] - w - gap;
        x = Math.max(gap,Math.min(x,width - w - gap));
        const y = Math.max(gap,Math.min(point[1] - 24,height - h - gap));
        tooltipAnchor = {key,x,y};
        return [x,y];
      }, ...option.tooltip};
    const prior = instances.get(node);
    if (prior) {
      prior.option = option;
      if (prior.chart) prior.chart.setOption(option, true);
    } else {
      const state = {option, chart:null};
      instances.set(node, state);
      if (observer) observer.observe(node); else activate(node, state);
    }
  }
  function collectedIO(system, processes, full=false) {
    const points = system.cycle_axis.map(axis => ({segment:system.segment,
      cycle:axis[axisIndex.cycle], ts:axis[axisIndex.ts],
      ...Object.fromEntries(io.map(f => [f, null]))}));
    // Merged system has offset cycles; full_cycles rows keep original cycle numbers.
    // Map original (segment, cycle) → offset cycle for lookup.
    const offsets = system.segment == null ? new Map(
      (data.merged_segment_offsets || []).map(([seg, off]) => [seg, off])) : null;
    const byCycle = new Map(points.map(p => [p.cycle, p]));
    for (const process of processes) {
      if (system.segment != null && process.segment !== system.segment) continue;
      // Merged processes already carry offset cycles; don't offset again.
      const off = offsets && !process.merged_process ? (offsets.get(process.segment) || 0) : 0;
      for (const row of process.full_cycles) {
        const point = byCycle.get(row[index.cycle] + off);
        if (!point || !valid(point.ts) || row[index.ts] !== point.ts || !(row[index.p_records] > 0)) continue;
        for (const f of io) {
          const value = row[index[f]];
          if (valid(value)) point[f] = sum([point[f],value]);
        }
      }
    }
    for (const point of points) for (const f of io) if (!valid(point[f])) point[f] = null;
    markRuns(points, io);
    return full ? points : sample(points);
  }
  function referenceSeries(system, ioPoints, fs) {
    const series = [];
    for (const f of fs) {
      if (f === 'cpu1c') series.push(...lineSeries(systemPoints(system), 'cpu_single_core',
        '系统 CPU · 单核口径', '#ff6b6b'));
      else if (f === 'rss_kb') series.push(...lineSeries(systemPoints(system), 'mem_used_mb',
        '系统 · 已使用内存', palette[0]));
      else if (io.includes(f)) series.push(...lineSeries(ioPoints, f,
        '已采集进程 IO 合计 · ' + labels[f], ioColors[io.indexOf(f)], 1, 0, false, true));
    }
    series.forEach(s => { s.lineStyle.width = 1.5; s.z = 5; });
    return series;
  }
  function plot(node, members, fs, {total=false, points=null, unit='', fieldLabels=labels, references=[], gaps=null}={}) {
    const series = [...references];
    members.forEach((p, n) => {
      const source = points || (total ? cumulative(p, fs) : hasFullCycles(p)
        ? markRuns(fullPoints(p),[...fields,'rss_mb']) : p.series.points);
      fs.forEach((f, j) => series.push(...lineSeries(source, f, (p.pids ? processLabel(p) : p.name) + ' · ' + (fieldLabels[f] || f),
        palette[(n * fs.length + j) % palette.length], f === 'rss_kb' ? 1024 : 1, 0, false, io.includes(f))));
    });
    const option = {series, yAxis:{type:'value',name:unit,splitLine:{lineStyle:{color:'#334155'}}},
      title:series.length ? undefined : {text:'暂无有效曲线 / 请先选择进程',left:'center',top:'center',textStyle:{color:'#94a3b8',fontSize:14}}};
    applyGapMarks(option, gaps, topCycles ? 'value' : 'time');
    draw(node, option);
  }
  // Index exact samples once per selected stream; duplicates remain conflicts.
  function overlayStream(points, fs) {
    const samples = new Map(), cycles = new Map(), byCycle = new Map();
    for (const p of points) {
      if (Number.isInteger(p.cycle)) byCycle.set(p.cycle, byCycle.has(p.cycle) ? null : p);
      if (!valid(p.ts)) continue;
      if (!cycles.has(p.ts)) cycles.set(p.ts, new Set());
      cycles.get(p.ts).add(p.cycle);
      const key = JSON.stringify([p.cycle, p.ts]);
      samples.set(key, samples.has(key) ? null : p);
    }
    return {points:markRuns(points, fs), samples, cycles, byCycle};
  }
  function overlayTooltip(entries, unit, node) {
    let anchor;
    return {trigger:'axis', renderMode:'html', confine:false, appendToBody:true,enterable:true, hideDelay:1000, displayTransition:false, transitionDuration:0,
      backgroundColor:'#172033cc', borderColor:'#47556966', borderWidth:1, padding:0,
      textStyle:{color:'#e8eeff',fontSize:12},
      extraCssText:'border-radius:12px;box-shadow:0 12px 36px #00000040;backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);white-space:normal;',
      position(point, params, dom, rect, size) {
        const bounds = node.getBoundingClientRect(), gap = 12;
        const width = document.documentElement.clientWidth, height = document.documentElement.clientHeight;
        const [w,h] = size.contentSize, px = bounds.left + point[0], py = bounds.top + point[1];
        const key = [bounds.left,bounds.top,width,height,w,h].join(',');
        // A narrow entry bridge prevents the card from chasing a pointer moving into it.
        if (anchor?.key === key && px >= anchor.x - 10 && px <= anchor.x + w + 10
            && py >= anchor.y && py <= anchor.y + h) return [anchor.x - bounds.left,anchor.y - bounds.top];
        let x = px + gap;
        if (x + w > width - gap) x = px - w - gap;
        x = Math.max(gap,Math.min(x,width - w - gap));
        const y = Math.max(gap,Math.min(py - 24,height - h - gap));
        anchor = {key,x,y};
        return [x - bounds.left, y - bounds.top];
      },
      formatter(params) {
        const axis = Number(params[0]?.axisValue), cycles = new Set();
        if (!valid(axis)) return '';
        const times = new Set(topCycles ? entries.map(entry => entry.stream.byCycle.get(axis)?.ts).filter(valid) : []);
        const ts = topCycles ? (times.size === 1 ? [...times][0] : null) : axis;
        for (const entry of entries) for (const cycle of entry.stream.cycles.get(ts) || []) cycles.add(cycle);
        const cycle = topCycles ? axis : cycles.size === 1 ? [...cycles][0] : null;
        const box = el('div', null, 'overlay-tooltip');
        box.append(el('strong', (valid(ts) ? fullTimeLabel(ts) : '原始时间不唯一或缺失') +
          (cycle == null ? '' : ' · 周期 ' + cycle), 'overlay-tooltip-heading'));
        const list = el('div', null, 'overlay-tooltip-list');
        const visible = entries.map((entry, n) => {
          const ownCycles = entry.stream.cycles.get(ts);
          const ownCycle = ownCycles?.size === 1 ? [...ownCycles][0] : null;
          const point = topCycles ? entry.stream.byCycle.get(axis)
            : ownCycle == null ? null : entry.stream.samples.get(JSON.stringify([ownCycle, ts]));
          const raw = point?.[entry.field];
          return {entry, n, point, value:valid(raw) && (!topCycles || valid(point.ts)) ? scaleMetric(raw,1,entry.divisor) : null};
        }).filter(item => valid(item.value)).sort((a,b) => b.value - a.value || a.n - b.n);
        visible.forEach(({entry, n, value, point}) => {
          const row = el('div', null, 'overlay-tooltip-row' + (entry.reference ? ' is-reference' : ''));
          const dot = el('i', null, 'overlay-tooltip-dot');
          dot.style.backgroundColor = entry.color || (entry.reference ? '#ff6b6b' : palette[n % palette.length]);
          row.append(dot, el('span', entry.name + '：', 'overlay-tooltip-name'),
            el('b', unitText(value,unit), 'overlay-tooltip-value'));
          if (topCycles && times.size !== 1) row.append(el('span', '原始时间 ' + fullTimeLabel(point.ts)));
          list.append(row);
        });
        box.append(list);
        box.style.color = '#e8eeff';
        box.querySelector('.overlay-tooltip-heading').style.cssText = 'color:#bdd6ff;border-color:#99aacd33';
        list.style.scrollbarColor = '#60759b #172033';
        box.querySelectorAll('.overlay-tooltip-row').forEach(row => {
          row.style.borderColor = '#99aacd14';
          if (row.classList.contains('is-reference')) row.style.backgroundColor = '#6caaff0a';
        });
        box.querySelectorAll('.overlay-tooltip-value').forEach(value => {
          value.style.color = '#fff';
        });
        return box;
      }};
  }
  function plotOverlay(node, entries, unit, gaps=null) {
    const series = entries.flatMap((entry, n) => {
      const curves = lineSeries(entry.stream.points, entry.field, entry.name,
        entry.color || (entry.reference ? '#ff6b6b' : palette[n % palette.length]), entry.divisor, 0, true,
        io.includes(entry.field) || entry.field === 'mem_used_mb');
      if (entry.reference) curves.forEach(s => { s.lineStyle.width = 1.5; s.z = 5; });
      return curves;
    });
    const option = {series, tooltip:overlayTooltip(entries, unit, node),
      yAxis:{type:'value',name:unit,splitLine:{lineStyle:{color:'#334155'}}},
      title:series.length ? undefined : {text:'暂无有效曲线 / 请先选择进程',left:'center',top:'center',textStyle:{color:'#94a3b8',fontSize:14}}};
    applyGapMarks(option, gaps, topCycles ? 'value' : 'time');
    draw(node, option);
  }
  function rank(ps, field, key) {
    const value = p => metric(p,field,key);
    return ps.filter(p => valid(value(p))).sort((a,b) => value(b)-value(a) || a.name.localeCompare(b.name)).slice(0,30);
  }
  function bars(node, ps, field, key) {
    const ranked = rank(ps,field,key);
    draw(node, {tooltip:{trigger:'axis',renderMode:'richText',confine:true}, legend:{show:false},
      xAxis:{type:'value',name:field === 'rss_kb' ? 'MB' : '%'},
      yAxis:{type:'category',inverse:true,data:ranked.map(processLabel),axisLabel:{width:250,overflow:'truncate'}},
      series:[{type:'bar',barMaxWidth:18,data:ranked.map((p,i) => ({value:metric(p,field,key),itemStyle:{color:palette[i%palette.length]}}))}],
      dataZoom:[],grid:{left:20,right:65,top:30,bottom:35,containLabel:true}});
  }
  function exactStats(points, f) {
    const values = points.map(p => roundMetric(p[f])).filter(valid).sort((a,b) => a-b);
    const count = values.length;
    const totalCents = values.reduce((total,value) => total + centsOf(value),0n);
    const percentile = q => count ? values[Math.ceil(q*count)-1] : null;
    return {count, min:count ? values[0] : null,
      avg:count ? fromCents(roundedRatio(totalCents,BigInt(count))) : null,
      p95:percentile(.95), p99:percentile(.99), max:count ? values[count-1] : null,
      total:count ? fromCents(totalCents) : null};
  }
  // Python already computed precise statistics from the full stream (display_precision).
  // Only recompute when that marker is absent (legacy reports) or for rss_mb fallback.
  function prepareMetrics(p) {
    if (data.display_precision === 'half-up-2' && p.display_metrics?.rss_mb) {
      // Precise statistics already provided; ensure rss_mb is present in display_metrics.
      if (!p.display_metrics.rss_mb && hasFullCycles(p)) {
        const points = fullPoints(p);
        p.display_metrics.rss_mb = exactStats(points,'rss_mb');
      }
      return;
    }
    const points = hasFullCycles(p) ? fullPoints(p) : (p.chart_samples || []).map(row => ({
      cpu1c:roundMetric(row[2]), rss_mb:scaleMetric(row[3],1,1024)
    }));
    p.display_metrics = {...p.display_metrics,
      rss_mb:p.display_metrics?.rss_mb || exactStats(points,'rss_mb')};
    for (const field of (hasFullCycles(p) ? fields : ['cpu1c'])) {
      if (p.metrics?.[field]) p.metrics[field] = exactStats(points,field);
    }
  }
  // Never derive MB statistics from chart samples when full data is available.
  function mergeFull(system, members) {
    if (!members.length) throw new Error('请先选择进程');
    const segments = new Set(members.map(p => p.segment));
    if (system.segment != null && segments.size > 1) throw new Error('只能选择同一采集段的进程');
    const dropped = members.filter(p => !hasFullCycles(p) && !p.memberIds && !p.dp_only);
    if (dropped.length) throw new Error('进程「' + dropped.map(p => p.name).join('、') + '」的详细采样已省略（CPU P95 为 0 且极少活跃），无法参与精确合并');
    const maps = members.map(p => {
      const rows = new Map();
      for (const row of p.full_cycles) {
        const cycle = row[index.cycle];
        rows.set(cycle, rows.has(cycle) ? null : row);
      }
      return rows;
    });
    const points = system.cycle_axis.map(axis => {
      const cycle = axis[axisIndex.cycle], ts = axis[axisIndex.ts];
      const rows = maps.map(map => map.get(cycle));
      const aligned = valid(ts) && rows.every(row => row && valid(row[index.ts]) && row[index.ts] === ts);
      const p = {segment:system.segment ?? members[0]?.segment, cycle, ts:aligned ? ts : null};
      if (topCycles) p.pids = rows.flatMap((row,i) => {
        const pids = row?.[index.pids];
        return Array.isArray(pids) && pids.length ? pids.map(pid => pid == null ? null : i + ':' + pid) : [null];
      });
      const mergeFields = [...new Set([...fields,'rss_mb'])];
      for (const f of mergeFields) {
        const values = rows.map(row => !aligned ? null : f === 'rss_mb'
          ? scaleMetric(row[index.rss_kb],1,1024) : roundMetric(row[index[f]]));
        p[f] = values.every(valid) ? sum(values) : null;
      }
      return p;
    });
    const mergeFields = [...new Set([...fields,'rss_mb'])];
    markRuns(points, mergeFields);
    return {points, metrics:Object.fromEntries(mergeFields.map(f => [f,exactStats(points,f)]))};
  }
  function mergeTable(result, cycles) {
    const container = el('div');
    for (const group of [['cpu1c'], ['rss_kb'], io]) {
      const wrap = el('div', null, 'scroll'), table = el('table'), head = el('thead'), body = el('tbody');
      const tr = el('tr'), isCPU = group[0] === 'cpu1c', isIO = io.includes(group[0]);
      const headers = ['指标 / 单位','有效周期','时段周期覆盖 %','最小','均值','P95','P99','峰值'];
      if (isCPU) headers.push('P95K KDMIPS','峰值K KDMIPS');
      if (isIO) headers.push('有效累计');
      headers.forEach(t => tr.append(el('th',t))); head.append(tr);
      for (const f of group) {
        const m = result.metrics[f === 'rss_kb' ? 'rss_mb' : f];
        const row = el('tr');
        const values = [scaleMetric(m.count,100,cycles),
          ...['min','avg','p95','p99','max'].map(k => roundMetric(m[k]))];
        if (isCPU) values.push(...['p95','max'].map(k => scaleMetric(m[k],28.75,100)));
        if (isIO) values.push(m.total);
        row.append(el('td',labels[f] + (isIO ? '' : ' / ' + (f === 'rss_kb' ? 'MB' : '%'))),
          el('td',fmtCount(m.count)));
        values.forEach((v,i) => row.append(el('td',isIO && i > 0 ? fmtIO(v,i < values.length - 1) : fmt(v)))); body.append(row);
      }
      table.append(head,body); wrap.append(table); container.append(wrap);
    }
    return container;
  }
  function setupFocusTable(wrap, toggle) {
    const table = wrap.querySelector('table');
    const groups = Array.from(table.tBodies);
    const input = wrap.querySelector('.table-search');
    const standards = wrap.querySelector('.show-standards');
    const count = wrap.querySelector('.table-count');
    // Focus table has its own module visibility, independent of global showAllModules.
    // Default: only "应用服务" rows visible; long-press the count + password to unlock all.
    let focusUnlocked = false;
    let pressTimer = null;
    const appGroups = groups.filter(g => g.dataset.module === '应用服务');
    const defaultTotal = appGroups.length || groups.length;
    const filter = () => {
      const query = input.value.trim().toLocaleLowerCase();
      groups.forEach(group => {
        const hideModule = group.dataset.module !== undefined && !focusUnlocked && group.dataset.module !== '应用服务';
        group.hidden = hideModule || !group.dataset.search.toLocaleLowerCase().includes(query);
      });
      const visible = groups.filter(group => !group.hidden).length;
      const total = focusUnlocked ? groups.length : defaultTotal;
      count.textContent = visible + ' / ' + total + ' 个进程';
      wrap.querySelector('.scroll').scrollTop = 0;
    };
    // Long-press the count to open a custom password dialog (prompt() is blocked
    // by CSP sandbox without allow-modals and some embedded WebViews).
    const startPress = () => { pressTimer = setTimeout(() => {
      pressTimer = null;
      const overlay = el('div'); overlay.className = 'unlock-overlay';
      const dialog = el('div'); dialog.className = 'unlock-dialog';
      const label = el('label', '请输入密码以展示全部模块进程：');
      const field = el('input'); field.type = 'password'; field.placeholder = '密码';
      const btns = el('div'); btns.className = 'unlock-btns';
      const confirm = el('button', '确认'); confirm.type = 'button';
      const cancel = el('button', '取消'); cancel.type = 'button'; cancel.className = 'secondary';
      btns.append(confirm, cancel);
      dialog.append(label, field, btns);
      overlay.append(dialog);
      const close = ok => { overlay.remove(); if (ok && field.value === '888666') { focusUnlocked = true; filter(); } };
      confirm.addEventListener('click', () => close(true));
      cancel.addEventListener('click', () => close(false));
      field.addEventListener('keydown', e => {
        if (e.key === 'Enter') close(true);
        if (e.key === 'Escape') close(false);
      });
      overlay.addEventListener('click', e => { if (e.target === overlay) close(false); });
      document.body.append(overlay);
      field.focus();
    }, 600); };
    const cancelPress = () => { if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; } };
    if (count.style) { count.style.userSelect = 'none'; count.style.cursor = 'pointer'; }
    count.addEventListener('mousedown', startPress);
    count.addEventListener('mouseup', cancelPress);
    count.addEventListener('mouseleave', cancelPress);
    count.addEventListener('touchstart', startPress, {passive: true});
    count.addEventListener('touchend', cancelPress);
    count.addEventListener('touchcancel', cancelPress);
    input.addEventListener('input',filter);
    standards.addEventListener('change',() => {
      groups.forEach(group => {
        const identity = group.querySelector('.focus-identity');
        const measured = group.querySelector('.measured');
        const rows = group.querySelectorAll('.standard');
        identity.rowSpan = standards.checked ? 3 : 1;
        (standards.checked ? rows[0] : measured).prepend(identity);
        rows.forEach(row => { row.hidden = !standards.checked; });
      });
    });
    Array.from(table.tHead.rows[0].cells).forEach((th, column) => {
      if (column === 1) return;
      const button = el('button'); button.type = 'button';
      button.append(...Array.from(th.childNodes)); th.append(button);
      button.setAttribute('aria-label',column === 0 ? '按进程名称排序' : '按当前实测 ' + th.textContent + ' 排序');
      let direction = 1;
      button.addEventListener('click',() => {
        table.tHead.querySelectorAll('th').forEach(h => h.removeAttribute('aria-sort'));
        th.setAttribute('aria-sort',direction === 1 ? 'ascending' : 'descending');
        const value = group => column === 0 ? group.querySelector('.focus-identity strong').textContent
          : group.querySelectorAll('.measured td[data-sort]')[column - 2].dataset.sort;
        groups.sort((a,b) => {
          const x = value(a), y = value(b);
          if (x === '' || y === '') return x === y ? 0 : x === '' ? 1 : -1;
          return direction * (column > 1 ? Number(x) - Number(y) : x.localeCompare(y,'zh-CN',{numeric:true}));
        });
        table.append(...groups); direction *= -1;
      });
    });
    groups.forEach(group => {
      const row = group.querySelector('.measured');
      if (!row.dataset.process) return;
      row.addEventListener('click',() => toggle(row.dataset.process));
      row.addEventListener('keydown',e => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(row.dataset.process); }
      });
    });
    filter();
  }
  function normalizeTable(wrap) {
    const headers = Array.from(wrap.querySelectorAll('thead tr:first-child th'),th => th.textContent);
    const lookup = new Map(data.processes.map(p => [p.id,p]));
    wrap.querySelectorAll('tr[data-process]').forEach(row => {
      const p = lookup.get(row.dataset.process);
      if (!p) return;
      row.dataset.search = (row.dataset.search || '') + ' ' + (p.pids || []).join(', ');
      const writeValue = (cell,value,integer=false) => {
        cell.dataset.sort = valid(value) ? String(value) : '';
        cell.textContent = (integer ? fmtCount : fmt)(value);
      };
      if (row.classList.contains('measured')) {
        const values = [metric(p,'cpu1c','p95'),scaleMetric(metric(p,'cpu1c','p95'),28.75,100),
          metric(p,'cpu1c','max'),scaleMetric(metric(p,'cpu1c','max'),28.75,100),
          metric(p,'rss_kb','max'),scaleMetric(metric(p,'rd_kb','max'),1,1024),
          scaleMetric(metric(p,'wr_kb','max'),1,1024)];
        row.querySelectorAll('td[data-sort]').forEach((cell,i) => {
          writeValue(cell,values[i]);
          if (i >= 5) {
            const raw = metric(p,i === 5 ? 'rd_kb' : 'wr_kb','max');
            cell.dataset.ioUnit = 'cycle';
            cell.dataset.ioKb = valid(raw) ? String(raw) : '';
            cell.textContent = fmtIO(raw,true);
          }
        });
        const group = row.closest('tbody');
        group.dataset.search = (group.dataset.search || '') + ' ' + (p.pids || []).join(', ');
        const identity = group.querySelector('.focus-identity');
        if (identity && !identity.querySelector('.process-pid')) identity.append(el('span',pidLabel(p),'process-pid'));
        return;
      }
      Array.from(row.cells).forEach((cell,i) => {
        const header = headers[i] || '';
        if (header === 'PID变化') { writeValue(cell,p.pid_changes,true); return; }
        const field = /内存/.test(header) ? 'rss_kb' : /CPU/.test(header) ? 'cpu1c'
          : /累计读|物理读/.test(header) ? 'rd_kb' : /累计写|物理写/.test(header) ? 'wr_kb'
          : /逻辑读/.test(header) ? 'rchar_kb' : /逻辑写/.test(header) ? 'wchar_kb' : null;
        const key = /有效周期/.test(header) ? 'count' : /P99/i.test(header) ? 'p99'
          : /P95/i.test(header) ? 'p95' : /峰值/.test(header) ? 'max'
          : /均值/.test(header) ? 'avg' : /累计/.test(header) ? 'total' : null;
        if (!field || !key) return;
        let value = metric(p,field,key);
        if (/KDMIPS/.test(header)) value = scaleMetric(value,28.75,100);
        if (io.includes(field) && key !== 'count') cell.dataset.ioUnit = key === 'total' ? 'total' : 'cycle';
        writeValue(cell,value,key === 'count');
      });
      const column = headers.indexOf('PID'), cell = row.cells[column];
      if (column >= 0 && cell) {
        cell.textContent = pidLabel(p); cell.title = pidLabel(p); cell.dataset.sort = pidLabel(p);
      }
    });
    wrap.querySelectorAll('td[data-sort]').forEach(cell => {
      const raw = cell.dataset.sort, value = Number(raw);
      if (!raw || !valid(value)) return;
      const header = headers[cell.cellIndex] || '';
      if (/^(PID|序号|记录ID|周期|行号)$/.test(header)) return;
      // Peak durations retain millisecond precision and their original sort value.
      if (wrap.dataset.table === 'cpu-peaks' && header === '上涨秒数') {
        cell.textContent = value.toLocaleString('zh-CN', {maximumFractionDigits:3});
        return;
      }
      const integer = /有效样本|有效周期|PID变化|样本数|记录数/.test(header);
      const rounded = integer ? value : roundMetric(value);
      cell.dataset.sort = String(rounded);
      const ioValue = cell.dataset.ioKb === undefined ? rounded : cell.dataset.ioKb === '' ? null : Number(cell.dataset.ioKb);
      cell.textContent = cell.dataset.ioUnit ? fmtIO(ioValue,cell.dataset.ioUnit === 'cycle') : (integer ? fmtCount : fmt)(rounded);
    });
  }
  function setupTable(wrap, toggle) {
    normalizeTable(wrap);
    if (wrap.dataset.table === 'excel') return setupFocusTable(wrap,toggle);
    const table = wrap.querySelector('table'), rows = Array.from(table.tBodies[0].rows);
    const input = wrap.querySelector('.table-search'), count = wrap.querySelector('.table-count');
    const systemToggle = wrap.dataset.table === 'all' ? wrap.querySelector('.show-system-processes') : null;
    const filter = () => {
      const query = (input?.value || '').toLocaleLowerCase().trim();
      for (const row of rows) {
        const hideSystem = systemToggle && !systemToggle.checked && row.dataset.systemProcess === 'true';
        row.hidden = hideSystem || !(row.textContent + ' ' + (row.dataset.search || '')).toLocaleLowerCase().includes(query);
      }
      if (count) count.textContent = rows.filter(row => !row.hidden).length + ' / ' + rows.length + ' 行';
      const scroll = wrap.querySelector('.scroll');
      if (scroll) scroll.scrollTop = 0;
    };
    if (input) input.addEventListener('input',filter);
    if (systemToggle) systemToggle.addEventListener('change',filter);
    filter();
    if (input) Array.from(table.tHead.rows[0].cells).forEach((th, column) => {
      const button = el('button',th.textContent); button.type = 'button'; th.replaceChildren(button);
      let direction = 1;
      button.addEventListener('click',() => {
        table.querySelectorAll('th').forEach(h => h.removeAttribute('aria-sort'));
        th.setAttribute('aria-sort',direction === 1 ? 'ascending' : 'descending');
        rows.sort((a,b) => {
          const x = a.cells[column].dataset.sort, y = b.cells[column].dataset.sort;
          if (x === '' || y === '') return x === y ? 0 : x === '' ? 1 : -1;
          return direction * (Number.isFinite(Number(x)) && Number.isFinite(Number(y)) ? Number(x)-Number(y) : x.localeCompare(y,'zh-CN',{numeric:true}));
        });
        table.tBodies[0].append(...rows); direction *= -1;
      });
    });
    rows.filter(row => row.dataset.process).forEach(row => {
      row.addEventListener('click',() => toggle(row.dataset.process));
      row.addEventListener('keydown',e => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(row.dataset.process); }
      });
    });
  }
  function setupPidMonitor(root) {
    const input = root.querySelector('.pid-search');
    const count = root.querySelector('.pid-count');
    const empty = root.querySelector('.pid-empty');
    const groups = [...root.querySelectorAll('tbody[data-pid-search]')];
    const indexed = groups.map(group => ({group, search:group.dataset.pidSearch.toLowerCase(),
      changes:Math.max(0, group.querySelectorAll('tr').length - 1)}));
    function filter() {
      const query = input.value.trim().toLowerCase();
      let visible = 0, changes = 0;
      indexed.forEach(item => {
        item.group.hidden = !item.search.includes(query);
        if (!item.group.hidden) { visible++; changes += item.changes; }
      });
      count.textContent = '匹配进程 ' + visible + ' / ' + groups.length + ' · PID 集合变化 ' + changes + ' 次';
      empty.hidden = visible > 0;
      empty.textContent = groups.length ? '没有匹配的进程，请尝试名称或历史 PID。'
        : (root.dataset?.merged != null ? '未观察到 PID 集合变化。' : '本采集段未观察到 PID 集合变化。');
    }
    input.addEventListener('input', filter);
    filter();
  }
  function plotExceedances(node, system, gaps) {
    const exceed = system.cpu_exceedances, points = exceed.timeline || [];
    const threshold = exceed.thresholds[0]?.threshold ?? 85;
    const isOver = p => valid(p.cpu_total) && p.cpu_total > threshold;
    const color = p => p.cpu_total > 99 ? '#dc2626' : p.cpu_total > 95 ? '#f97316' : p.cpu_total > 90 ? '#fbbf24' : '#60a5fa';
    const label = value => {
      const p = points[Number(value)];
      return valid(p?.ts) ? timeLabel(p.ts) : '时间缺失';
    };
    const tooltip = {...overlayTooltip([], '%', node), trigger:'item',
      backgroundColor:'#172033', borderColor:'#475569', textStyle:{color:'#e8eeff',fontSize:12},
      formatter(params) {
        const p = points[params.dataIndex];
        if (!p || !isOver(p) || !valid(p.cpu_single_core)) return '';
        const box = el('div', null, 'overlay-tooltip');
        box.append(el('strong', (valid(p.ts) ? fullTimeLabel(p.ts) : '原始时间缺失') +
          ' · 周期 ' + fmtCount(p.cycle) + ' · 记录 ' + fmtCount(p.record_id), 'overlay-tooltip-heading'));
        const list = el('div', null, 'overlay-tooltip-list');
        const row = (name, value, reference=false) => {
          const line = el('div', null, 'overlay-tooltip-row' + (reference ? ' is-reference' : ''));
          const dot = el('i', null, 'overlay-tooltip-dot');
          dot.style.backgroundColor = reference ? color(p) : '#60a5fa';
          line.append(dot, el('span', name, 'overlay-tooltip-name'), el('b', value, 'overlay-tooltip-value'));
          list.append(line);
        };
        row('整机 CPU · 单核口径', fmt(p.cpu_single_core) + '%', true);
        row('整机利用率 · 满载100%', fmt(p.cpu_total) + '%', true);
        row('超标阈值 · 单核换算', fmt(scaleMetric(p.cpu_capacity,threshold,100)) + '%', true);
        const ranked = (p.processes || []).filter(proc => valid(proc.cpu1c))
          .slice().sort((a,b) => b.cpu1c - a.cpu1c);
        list.append(el('strong', '当时有效进程 ' + fmtCount(ranked.length) + ' 个 · CPU 降序'));
        ranked.forEach((proc, i) => row((i+1) + '. ' + proc.name + '（PID ' + proc.pid + '）', fmt(proc.cpu1c) + '%'));
        if (!ranked.length) list.append(el('div', '无有效进程样本'));
        box.append(list);
        return box;
      }};
    const series = [{type:'bar',name:'超标 CPU',barMaxWidth:28,
        data:points.map(p => ({value:isOver(p) && valid(p.cpu_single_core) ? p.cpu_single_core : null,
          itemStyle:{color:color(p)}}))}];
    if (gaps?.timelineMarks?.length) {
      series[0].markLine = {silent:true, symbol:'none',
        lineStyle:{color:'#fbbf2488', type:'dashed', width:1.5},
        label:{show:true, position:'insideEndTop', formatter:gaps.fmtGap(gaps.gaps[0].ms),
          color:'#fbbf24', fontSize:10},
        data:gaps.timelineMarks.map(x => [{xAxis:x},{xAxis:x}])};
    }
    draw(node, {tooltip, legend:{show:false},
      title:exceed.total ? undefined : {text:'无整机 CPU 超过 ' + fmt(threshold) + '% 的样本',
        left:'center',top:'center',textStyle:{color:'#94a3b8',fontSize:14}},
      xAxis:{type:'category',data:points.map((p,i) => String(i)),
        name:'本机时间（按采样顺序等距）',nameLocation:'middle',nameGap:30,
        axisLabel:{formatter:label,hideOverlap:true},splitLine:{show:false}},
      yAxis:{type:'value',name:'CPU · 单核 %',min:0},
      dataZoom:[{type:'slider',filterMode:'none',bottom:8,height:18,borderColor:'#475569',
        textStyle:{color:'#94a3b8'},labelFormatter:(value, text) => label(text ?? value)}],
      series});
  }
  const peakPointers = new WeakMap();
  function plotCpuPeaks(node, system, gaps) {
    // Capture before ZRender processes the move, including the gap into the HTML card.
    if (!peakPointers.has(node)) {
      const pointer = {};
      peakPointers.set(node, pointer);
      node.addEventListener?.('mousemove', event => {
        pointer.x = event.clientX; pointer.y = event.clientY;
      }, true);
    }
    const pointer = peakPointers.get(node);
    const points = system.cpu_exceedances.timeline || [], peaks = system.cpu_peaks || {events:[]};
    const events = new Map(peaks.events.map(e => [e.index,e]));
    const drops = new Map((peaks.drops || []).map(d => [d.index,d]));
    const fields = [['cpu_single_core','整机 CPU','#ff6b6b'],
      ['cpu_user_single_core','用户态','#60a5fa'],['cpu_sys_single_core','内核态 sys','#fbbf24'],
      ['cpu_irq_single_core','中断 irq+softirq','#a78bfa'],['cpu_iow_single_core','iowait','#34d399']];
    const label = value => valid(points[Number(value)]?.ts) ? timeLabel(points[Number(value)].ts) : '时间缺失';
    const percent = value => valid(value) ? fmt(value) + '%' : '—';
    const delta = value => valid(value) ? (value > 0 ? '+' : '') + fmt(value) + ' 个百分点' : '—（无可比样本）';
    const dropText = value => valid(value) ? (value > 0 ? '下降 ' : value < 0 ? '上升 ' : '') + fmt(Math.abs(value)) + ' 个百分点' : '—（无可比样本）';
    let cached;
    const tooltip = {...overlayTooltip([], '%', node), trigger:'axis',
      backgroundColor:'#172033',borderColor:'#475569',textStyle:{color:'#e8eeff',fontSize:12},
      formatter(params) {
        // Keep the selected peak while crossing the short gap into its card.
        // Item hits still win, so moving directly onto another marker selects it.
        if (Array.isArray(params) && params.length && (cached?.event || cached?.drop)) {
          const rect = cached.box.getBoundingClientRect?.();
          if (rect?.width > 0 && rect.height > 0 && pointer.x >= rect.left - 14 &&
              pointer.x <= rect.right + 14 && pointer.y >= rect.top && pointer.y <= rect.bottom) return cached.box;
        }
        // Scatter dataIndex is event-local; line dataIndex includes gap separators.
        const rawIndex = Array.isArray(params) ? params[0]?.axisValue : params?.data?.[0] ?? params?.value?.[0];
        if ((typeof rawIndex !== 'number' && typeof rawIndex !== 'string') || String(rawIndex).trim() === '') return '';
        const index = Number(rawIndex);
        if (!Number.isInteger(index) || index < 0 || index >= points.length) return '';
        const p = points[index], event = events.get(index);
        if (!p) return '';
        const drop = drops.get(index);
        if (cached?.index === index && cached.processes === (event?.processes ?? drop?.processes)) return cached.box;
        const box = el('div', null, 'overlay-tooltip');
        box.append(el('strong', (valid(p.ts) ? fullTimeLabel(p.ts) : '原始时间缺失') +
          ' · 周期 ' + fmtCount(p.cycle), 'overlay-tooltip-heading'));
        const list = el('div', null, 'overlay-tooltip-list');
        const row = (name, value, color='#60a5fa') => {
          const line = el('div', null, 'overlay-tooltip-row');
          const dot = el('i', null, 'overlay-tooltip-dot'); dot.style.backgroundColor = color;
          line.append(dot, el('span', name, 'overlay-tooltip-name'), el('b', value, 'overlay-tooltip-value'));
          list.append(line);
        };
        fields.forEach(([field,name,color]) => row(name + ' · 单核',percent(p[field]),color));
        row('整机利用率 · 满载100%', percent(p.cpu_total));
        if (drop) {
          list.append(el('strong', '峰顶到谷底突降 · 已回落确认'));
          const peakPoint = Number.isInteger(drop.peak_index) ? points[drop.peak_index] : null;
          if (peakPoint) {
            row('峰顶 · 周期 ' + fmtCount(peakPoint.cycle), valid(peakPoint.ts) ? fullTimeLabel(peakPoint.ts) : '时间缺失');
            row('峰顶 CPU · 单核', percent(peakPoint.cpu_single_core));
          }
          row('突降时长', valid(drop.duration_seconds) ? drop.duration_seconds.toLocaleString('zh-CN', {maximumFractionDigits:3}) + ' 秒' : '—');
          row('峰顶→谷底降幅 · 单核', dropText(drop.delta_cpu1c));
          row('峰顶→谷底降幅 · 满载100%', dropText(drop.drop_total));
          row('用户态区间降幅 · 单核', dropText(drop.delta_user));
          row('内核态区间降幅 · 单核', dropText(drop.delta_sys));
          const comparable = proc => valid(proc.cpu1c) && valid(proc.peak_cpu1c) && valid(proc.delta_cpu1c);
          const ranked = drop.processes.filter(proc => (valid(proc.cpu1c) || valid(proc.interval_min_cpu1c)) &&
            (!comparable(proc) || proc.delta_cpu1c !== 0 || proc.interval_min_cpu1c < Math.min(proc.cpu1c, proc.peak_cpu1c)))
            .sort((a,b) => Number(comparable(b))-Number(comparable(a)) ||
              (comparable(a) && comparable(b) ? b.delta_cpu1c-a.delta_cpu1c :
                (a.interval_min_cpu1c ?? a.cpu1c)-(b.interval_min_cpu1c ?? b.cpu1c)) ||
              String(a.name).localeCompare(String(b.name)) || a.pid-b.pid);
          list.append(el('strong', '区间关联进程 ' + fmtCount(ranked.length) + ' 个 · 降幅降序，端点不可比置后' +
            (valid(drop.processes_total) && drop.processes_total > ranked.length ? '（仅显示前 ' + fmtCount(ranked.length) + '，共 ' + fmtCount(drop.processes_total) + '）' : '')));
          const processes = el('div', null, 'peak-process-list peak-tooltip-processes');
          const processRow = (values, heading=false) => {
            const line = el('div', null, 'peak-process-row' + (heading ? ' peak-process-head' : ''));
            values.forEach(value => line.append(el('span', value)));
            processes.append(line);
          };
          processRow(['应用 / 进程及区间最低', 'PID', '峰顶 %', '谷底 %', '降幅 · 百分点'], true);
          ranked.forEach((proc,i) => {
            processRow([(i+1) + '. ' + proc.name, String(proc.pid),
              percent(proc.peak_cpu1c), percent(proc.cpu1c),
              comparable(proc) ? dropText(proc.delta_cpu1c) : '—']);
            const nameCell = processes.children[processes.children.length-1].children[0];
            nameCell.append(el('small', '区间最低 ' + percent(proc.interval_min_cpu1c) +
              (valid(proc.interval_min_ts) ? ' · ' + fullTimeLabel(proc.interval_min_ts) : '') +
              (valid(proc.interval_min_cycle) ? ' · 周期 ' + fmtCount(proc.interval_min_cycle) : ''), 'peak-process-max'));
          });
          if (ranked.length) list.append(processes);
          else list.append(el('div','无降幅、中途下探或端点不可比的有效进程'));
        } else if (event) {
          list.append(el('strong', [event.is_rise ? '谷底到峰顶上涨' : '',event.is_maximum ? '整段最高点' : ''].filter(Boolean).join(' · ')));
          const before = Number.isInteger(event.valley_index) ? points[event.valley_index] : null;
          if (before) {
            row('谷底 · 周期 ' + fmtCount(before.cycle), valid(before.ts) ? fullTimeLabel(before.ts) : '时间缺失');
            row('谷底 CPU · 单核', percent(before.cpu_single_core));
            row('上涨时长', valid(event.duration_seconds) ? event.duration_seconds.toLocaleString('zh-CN', {maximumFractionDigits:3}) + ' 秒' : '—');
            row('峰顶状态', event.confirmed ? '已回落确认' : '未确认（连续块结束）');
          } else row('谷底 / 峰顶状态', '无可比谷底 · 仅整段最高点');
          row('谷底→峰顶总增量 · 单核',delta(event.delta_cpu1c));
          row('谷底→峰顶增量 · 满载100%',delta(event.delta_total));
          row('用户态区间增量 · 单核',delta(event.delta_user));
          row('内核态区间增量 · 单核',delta(event.delta_sys));
          row('辅助：较前一周期 · 满载100%',delta(event.previous_sample_delta_total));
          const comparable = proc => valid(proc.cpu1c) && valid(proc.previous_cpu1c) && valid(proc.delta_cpu1c);
          const ranked = event.processes.filter(proc => (valid(proc.cpu1c) || valid(proc.interval_max_cpu1c)) &&
            (!comparable(proc) || proc.delta_cpu1c !== 0 || proc.interval_max_cpu1c > Math.max(proc.cpu1c, proc.previous_cpu1c)))
            .sort((a,b) => Number(comparable(b))-Number(comparable(a)) ||
              (comparable(a) && comparable(b) ? b.delta_cpu1c-a.delta_cpu1c :
                (b.interval_max_cpu1c ?? b.cpu1c)-(a.interval_max_cpu1c ?? a.cpu1c)) ||
              String(a.name).localeCompare(String(b.name)) || a.pid-b.pid);
          list.append(el('strong', '区间关联进程 ' + fmtCount(ranked.length) + ' 个 · 净增量降序，端点不可比置后' +
            (valid(event.processes_total) && event.processes_total > ranked.length ? '（仅显示前 ' + fmtCount(ranked.length) + '，共 ' + fmtCount(event.processes_total) + '）' : '')));
          const processes = el('div', null, 'peak-process-list peak-tooltip-processes');
          const processRow = (values, heading=false) => {
            const line = el('div', null, 'peak-process-row' + (heading ? ' peak-process-head' : ''));
            values.forEach(value => line.append(el('span', value)));
            processes.append(line);
          };
          processRow(['应用 / 进程及区间最高', 'PID', '峰顶 %', '谷底 %', '净增量 · 百分点'], true);
          ranked.forEach((proc,i) => {
            processRow([(i+1) + '. ' + proc.name, String(proc.pid),
              percent(proc.cpu1c), percent(proc.previous_cpu1c),
              comparable(proc) ? (proc.delta_cpu1c > 0 ? '+' : '') + fmt(proc.delta_cpu1c) : '—']);
            const nameCell = processes.children[processes.children.length-1].children[0];
            nameCell.append(el('small', '区间最高 ' + percent(proc.interval_max_cpu1c) +
              (valid(proc.interval_max_ts) ? ' · ' + fullTimeLabel(proc.interval_max_ts) : '') +
              (valid(proc.interval_max_cycle) ? ' · 周期 ' + fmtCount(proc.interval_max_cycle) : ''), 'peak-process-max'));
          });
          if (ranked.length) list.append(processes);
          else list.append(el('div','无净变化、中途冲高或端点不可比的有效进程'));
        } else list.append(el('div','非上涨峰顶、整段最高点或突降谷底；进程关联请查看彩色标记。'));
        box.append(list);
        cached = {index, event, drop, processes:event?.processes ?? drop?.processes, box};
        return box;
      }};
    const series = fields.map(([field,name,color]) => ({name,type:'line',showSymbol:false,
      connectNulls:false,lineStyle:{color,width:field === 'cpu_single_core' ? 3 : 1.5},itemStyle:{color},
      emphasis:{disabled:true},
      data:points.flatMap((p,i) => [...(i && !p.peak_comparable ? [[String(i),null]] : []),
        [String(i),p[field] ?? null]])}));
    series[0].markArea = {silent:true,label:{show:false},data:[...peaks.events
      .filter(e => e.is_rise && Number.isInteger(e.valley_index) && e.valley_index >= 0 && e.valley_index < e.index)
      .map(e => [{xAxis:String(e.valley_index),itemStyle:{color:e.confirmed ? '#ef444418' : '#fbbf2418',
        borderColor:e.confirmed ? '#ef444466' : '#fbbf2488',borderWidth:1,borderType:e.confirmed ? 'solid' : 'dashed'}},
        {xAxis:String(e.index)}]),
      ...(peaks.drops || []).filter(d => Number.isInteger(d.peak_index) && d.peak_index >= 0 && d.peak_index < d.index)
        .map(d => [{xAxis:String(d.peak_index),itemStyle:{color:'#38bdf818',borderColor:'#38bdf866',borderWidth:1}},
          {xAxis:String(d.index)}])]};
    for (const [flag,name,color] of [['is_rise','上涨峰顶','#ef4444'],['is_maximum','整段最高','#c084fc']]) {
      series.push({name,type:'scatter',z:5,tooltip:{trigger:'item'},
        symbolSize:flag === 'is_maximum' ? 16 : 10,itemStyle:{color},
        data:peaks.events.filter(e => e[flag] && valid(points[e.index]?.cpu_single_core))
          .map(e => [String(e.index),points[e.index].cpu_single_core])});
    }
    series.push({name:'突降谷底',type:'scatter',z:5,tooltip:{trigger:'item'},symbolSize:10,
      itemStyle:{color:'#38bdf8'},
      data:(peaks.drops || []).filter(d => valid(points[d.index]?.cpu_single_core))
        .map(d => [String(d.index),points[d.index].cpu_single_core])});
    if (gaps?.timelineMarks?.length) {
      series[0].markLine = {silent:true, symbol:'none',
        lineStyle:{color:'#fbbf2488', type:'dashed', width:1.5},
        label:{show:true, position:'insideEndTop', formatter:gaps.fmtGap(gaps.gaps[0].ms),
          color:'#fbbf24', fontSize:10},
        data:gaps.timelineMarks.map(x => [{xAxis:x},{xAxis:x}])};
    }
    draw(node, {tooltip,series,
      title:points.some(p => valid(p.cpu_single_core)) ? undefined : {text:'无可用单核系统 CPU 样本',left:'center',top:'center',textStyle:{color:'#94a3b8',fontSize:14}},
      xAxis:{type:'category',data:points.map((p,i) => String(i)),axisPointer:{animation:false},
        axisLabel:{formatter:label,hideOverlap:true},
        name:'本机时间（按采样顺序等距）',nameLocation:'middle',nameGap:30},
      yAxis:{type:'value',name:'CPU · 单核 %',min:0},
      dataZoom:[{type:'slider',filterMode:'none',bottom:8,height:18,labelFormatter:(value,text) => label(text ?? value)}]});
  }
  function setupSegment(system) {
    if (document.body?.dataset?.reportStyle === 'compact' && typeof window.setupCompactReport === 'function') {
      window.setupCompactReport(system, {data, valid, fmt, fmtCount, roundMetric, scaleMetric, fullTimeLabel,
        sum, exactStats, metric, pidLabel,processLabel, el, lineSeries, draw, setupTable});
      return;
    }
    const root = document.getElementById(system.id);
    const ps = system.segment == null ? data.processes : data.processes.filter(p => p.segment === system.segment);
    const byId = new Map(ps.map(p => [p.id,p]));
    const node = role => document.getElementById(system.id + '-' + role);
    const overlay = new Set(), selected = new Set(), mergedGroups = new Map();
    const ioFull = collectedIO(system, ps, true);
    const ioReference = sample(ioFull);
    const systemStream = overlayStream(systemPoints(system),
      ['cpu_single_core', 'cpu_irq', 'mem_used_mb']);
    const ioStream = overlayStream(ioFull, io), processStreams = new Map();
    function plotCompared(role, members, fs, unit) {
      if (!role.startsWith('overlay-')) {
        plot(node(role), members, fs, {unit, references:referenceSeries(system, ioReference, fs), gaps});
        return;
      }
      const entries = fs.map(f => ({reference:true, divisor:1,
        color:io.includes(f) ? ioColors[io.indexOf(f)] : f === 'rss_kb' ? palette[0] : '#ff6b6b',
        stream:io.includes(f) ? ioStream : systemStream,
        field:f === 'cpu1c' ? 'cpu_single_core' : f === 'rss_kb' ? 'mem_used_mb' : f,
        name:f === 'cpu1c' ? '系统 CPU · 单核口径' : f === 'rss_kb' ? '系统 · 已使用内存' : '已采集进程 IO 合计 · ' + labels[f]}));
      if (role === 'overlay-cpu') entries.push({reference:true, divisor:1,
        stream:systemStream, field:'cpu_irq', color:'#fbbf24',
        name:'系统中断 · irq+softirq · 单核口径'});
      for (const p of members) {
        if (!processStreams.has(p.id)) processStreams.set(p.id, overlayStream(fullPoints(p), ['cpu1c','rss_kb','rss_mb',...io]));
        for (const f of fs) entries.push({stream:processStreams.get(p.id), field:p.memberIds && f === 'rss_kb' ? 'rss_mb' : f,
          divisor:f === 'rss_kb' && !p.memberIds ? 1024 : 1, name:processLabel(p) + ' · ' + labels[f]});
      }
      plotOverlay(node(role), entries, unit, gaps);
    }
    let selectionVersion = 0;
    function refreshOverlay() {
      const members = [...overlay].map(id => byId.get(id));
      root.querySelectorAll('tr[data-process]').forEach(row => {
        const chosen = overlay.has(row.dataset.process);
        row.classList.toggle('selected',chosen); row.setAttribute('aria-selected',String(chosen));
      });
      const tags = root.querySelector('.selection-tags'); tags.replaceChildren();
      for (const p of members) {
        const button = el('button',processLabel(p) + ' ×'); button.type = 'button';
        button.setAttribute('aria-label','移除叠加 ' + p.name);
        button.addEventListener('click',() => toggle(p.id)); tags.append(button);
      }
      plotCompared('overlay-cpu',members,['cpu1c'],'%');
      plotCompared('overlay-rss',members,['rss_kb'],'MB');
      plotCompared('overlay-io',members,io,'KB/周期');
      const ioTotal = p => sum(['rd_kb','wr_kb'].map(f => metric(p,f,'total')));
      const ioPool = ps;
      const ioMembers = members.length ? members : [...ioPool].filter(p => io.some(f => valid(metric(p,f,'total')))).sort((a,b) =>
        (ioTotal(b) ?? 0) - (ioTotal(a) ?? 0) || a.name.localeCompare(b.name)).slice(0,5);
      for (const [role,fs] of [['physical',io.slice(0,2)],['logical',io.slice(2)]]) {
        plot(node('io-'+role),ioMembers,fs,{unit:'KB/周期',gaps});
        plot(node('io-'+role+'-total'),ioMembers,fs,{total:true,unit:'有效累计 KB',gaps});
      }
    }
    function toggle(id) {
      if (!byId.has(id)) return;
      overlay.has(id) ? overlay.delete(id) : overlay.add(id); refreshOverlay();
    }
    root.querySelectorAll('.data-table').forEach(table => setupTable(table,toggle));
    const allTable = root.querySelector('[data-table="all"]');
    allTable?.querySelector('.select-top15')?.addEventListener('click', () => {
      const visible = new Set(Array.from(allTable.querySelectorAll('tr[data-process]'))
        .filter(row => !row.hidden).map(row => row.dataset.process));
      rank(ps.filter(p => visible.has(p.id)), 'cpu1c', 'avg').slice(0,15)
        .forEach(p => overlay.add(p.id));
      refreshOverlay();
    });
    allTable?.querySelector('.clear-selection')?.addEventListener('click', () => {
      overlay.clear();
      refreshOverlay();
    });
    const gaps = system.segment == null ? gapInfo(system) : null;
    const overview = overviewOptions(system, gaps);
    for (const [role, option, fs, unit] of [
      ['system-cpu', overview.cpu, data.system_fields.filter(f => f.startsWith('cpu')), '%'],
      ['memory', overview.memory, ['mem_used_mb', data.system_fields.includes('mem_free_mb') ? 'mem_free_mb' : 'mem_avail_mb'], 'MB']
    ]) {
      const entries = fs.map(field => ({stream:systemStream,field,name:labels[field],divisor:1}));
      const tooltip = overlayTooltip(entries, unit, node(role));
      draw(node(role), {...option, tooltip:{...tooltip,
        formatter(params) {
          const visible = entries.filter(entry => params.some(p => p.seriesName === entry.name));
          return overlayTooltip(visible, unit, node(role)).formatter(params);
        }}});
    }
    plotExceedances(node('exceed'), system, gaps);
    plotCpuPeaks(node('cpu-peaks'), system, gaps);
    function drawRankCharts() {
      bars(node('cpu-top'),ps,'cpu1c','avg');
      bars(node('rss-top'),ps,'rss_kb','avg');
      plot(node('peak-top'),rank(ps,'cpu1c','max'),['cpu1c'],{unit:'%',fieldLabels:{cpu1c:'CPU'},gaps});
    }
    drawRankCharts();
    refreshOverlay();
    const search = root.querySelector('.merge-search');
    const mergeSystemToggle = root.querySelector('.merge-show-system-processes');
    const candidates = root.querySelector('.candidate-list'), chosenList = root.querySelector('.selected-list');
    const status = root.querySelector('.merge-status'), resultNode = root.querySelector('.merge-result');
    const apply = root.querySelector('.merge-apply'), addOverlay = root.querySelector('.merge-add-overlay');
    let pendingAggregate = null;
    function clearResult() {
      pendingAggregate = null;
      addOverlay.disabled = true;
      resultNode.replaceChildren();
      for (const [role,fs,unit] of [['cpu',['cpu1c'],'%'],['rss',['rss_kb'],'MB'],['io',io,'KB/周期']]) {
        plotCompared('merge-'+role,[],fs,unit);
      }
    }
    const checks = new Map();
    for (const p of ps) {
      const label = el('label'), check = el('input'); check.type = 'checkbox';
      check.value = p.id;
      label.title = processLabel(p) + (p.dp_only ? ' · DP-only' : '');
      label.dataset.search = p.name + ' ' + (p.pids || []).join(', ');
      label.append(check,el('span',label.title));
      check.addEventListener('change',() => {
        check.checked ? selected.add(p.id) : selected.delete(p.id); refreshSelection();
      });
      const name = p.name.trim();
      const isSystem = !name.startsWith('jkc') && (
        ['android','com.android','.','vendor','/apex/com.android','/system/','/vendor/'].some(prefix => name.startsWith(prefix)) ||
        (name.startsWith('[') && name.endsWith(']')) || !name.includes('.'));
      candidates.append(label); checks.set(p.id,{check,label,isSystem});
    }
    function refreshSelection() {
      selectionVersion++;
      chosenList.replaceChildren();
      for (const p of ps) checks.get(p.id).check.checked = selected.has(p.id);
      for (const id of selected) {
        const p = byId.get(id), row = el('div'), remove = el('button','移除'); remove.type = 'button';
        remove.setAttribute('aria-label','移除合并成员 ' + p.name);
        remove.addEventListener('click',() => { selected.delete(id); refreshSelection(); });
        row.title = processLabel(p);
        row.append(el('span',processLabel(p)),remove); chosenList.append(row);
      }
      root.querySelector('.merge-count').textContent = selected.size;
      apply.disabled = selected.size === 0;
      clearResult(); status.textContent = selected.size ? '选择已变更，请重新计算。'
        : (system.segment == null ? '请选择进程；无选择不生成零值统计。' : '请选择同段进程；无选择不生成零值统计。');
    }
    function filterCandidates() {
      const query = search.value.trim().toLocaleLowerCase();
      checks.forEach(({label,isSystem}) => {
        label.hidden = (!mergeSystemToggle.checked && isSystem) || !(label.dataset.search + ' ' + label.title).toLocaleLowerCase().includes(query);
      });
      candidates.scrollTop = 0;
    }
    search.addEventListener('input',filterCandidates);
    mergeSystemToggle.addEventListener('change',filterCandidates);
    filterCandidates();
    root.querySelector('.merge-clear').addEventListener('click',() => { selected.clear(); refreshSelection(); });
    addOverlay.addEventListener('click',() => {
      if (!pendingAggregate || pendingAggregate.memberIds.length < 2) return;
      const key = JSON.stringify(pendingAggregate.memberIds);
      if (!mergedGroups.has(key)) {
        const group = {...pendingAggregate, id:Symbol(key)};
        mergedGroups.set(key,group); byId.set(group.id,group);
      }
      const group = mergedGroups.get(key), alreadySelected = overlay.has(group.id);
      overlay.add(group.id); refreshOverlay();
      status.textContent = (alreadySelected ? '该合并组已在全进程曲线中：' : '已添加到上方全进程曲线：') +
        group.name + '。可与其他进程或合并组对比，点击全进程图表上方标签移除。';
    });
    apply.addEventListener('click',() => {
      const members = [...selected].sort().map(id => byId.get(id));
      if (!members.length) return;
      const version = selectionVersion;
      clearResult();
      apply.disabled = true; status.textContent = '正在按全部周期对齐并计算…';
      setTimeout(() => {
        if (version !== selectionVersion) return;
        try {
          const result = mergeFull(system,members), sampled = sample(result.points);
          const aggregate = {name:'合并（'+members.length+'个进程）：'+members.map(p => p.name).join(' + '),
            segment:system.segment, memberIds:members.map(p => p.id), series:{points:sampled}};
          resultNode.replaceChildren(el('h4','全量有效周期合并统计'),mergeTable(result,system.cycles));
          const complete = result.points.filter(p => fields.every(f => valid(p[f]))).length;
          status.textContent = '已对齐 '+system.cycles+' 个周期；七字段完整 '+complete+'；CPU有效周期 '+result.metrics.cpu1c.count+'。图表和统计均保留全量点。';
          plotCompared('merge-cpu',[aggregate],['cpu1c'],'%');
          plotCompared('merge-rss',[aggregate],['rss_kb'],'MB');
          plotCompared('merge-io',[aggregate],io,'KB/周期');
          pendingAggregate = aggregate;
          addOverlay.disabled = members.length < 2;
          status.textContent += members.length < 2 ? ' 至少合并两个进程后可添加到全进程曲线。' : ' 可点击“添加到全进程曲线”进行叠加对比。';
        } catch (error) { status.textContent = '合并失败：'+error.message; }
        finally { apply.disabled = selected.size === 0; }
      },0);
    });
    refreshSelection();
  }
  function setupChartFullscreen() {
    let active = null;
    function resizeChart(node) {
      const state = instances.get(node);
      if (!state) return;
      if (state.chart) {
        state.chart.dispatchAction({type:'hideTip'});
        state.chart.resize({animation:{duration:0}});
      } else activate(node,state);
    }
    // Wait two frames so the browser finishes layout/paint after the DOM move
    // before triggering the synchronous canvas resize. This avoids the jank
    // where resize runs mid-reflow and blocks the main thread.
    const resizeAfterLayout = node => requestAnimationFrame(() => requestAnimationFrame(() => resizeChart(node)));
    function leave() {
      if (!active) return;
      const {shell,node,button,anchor,overflow,focus,scrollX,scrollY} = active;
      active = null;
      anchor.replaceWith(shell);
      shell.classList.remove('is-fullscreen');
      shell.removeAttribute('role'); shell.removeAttribute('aria-modal');
      button.textContent = '全屏查看'; button.setAttribute('aria-expanded','false');
      document.body.style.overflow = overflow;
      if (focus?.isConnected) focus.focus({preventScroll:true});
      window.scrollTo({left:scrollX,top:scrollY,behavior:'instant'});
      resizeAfterLayout(node);
    }
    document.querySelectorAll('[data-chart]').forEach(node => {
      const shell = el('div',null,'chart-shell');
      const toolbar = el('div',null,'chart-toolbar');
      const title = node.getAttribute('aria-label') || '全进程图表';
      const button = el('button','全屏查看');
      button.type = 'button'; button.setAttribute('aria-expanded','false');
      button.setAttribute('aria-controls',node.id);
      shell.setAttribute('aria-label',title);
      toolbar.append(el('span',title),button);
      node.before(shell); shell.append(toolbar,node);
      button.addEventListener('click',() => {
        if (active?.shell === shell) { leave(); return; }
        leave();
        const anchor = el('div',null,'chart-placeholder');
        anchor.style.height = shell.getBoundingClientRect().height + 'px';
        anchor.setAttribute('aria-hidden','true');
        active = {shell,node,button,anchor,overflow:document.body.style.overflow,
          focus:document.activeElement,scrollX:window.scrollX,scrollY:window.scrollY};
        shell.before(anchor); document.body.append(shell);
        shell.classList.add('is-fullscreen');
        shell.setAttribute('role','dialog'); shell.setAttribute('aria-modal','true');
        button.textContent = '退出全屏（Esc）'; button.setAttribute('aria-expanded','true');
        document.body.style.overflow = 'hidden';
        button.focus({preventScroll:true});
        resizeAfterLayout(node);
      });
    });
    document.addEventListener('keydown',event => {
      if (!active) return;
      if (event.key === 'Escape') { event.preventDefault(); leave(); }
      else if (event.key === 'Tab') {
        event.preventDefault(); active.button.focus({preventScroll:true});
      }
    });
    window.addEventListener('beforeprint',leave);
  }
  // Yield to the main thread between heavy initialization chunks to avoid
  // browser "page unresponsive" prompts caused by long tasks (>5s).
  // Each chunk runs synchronously; the scheduler inserts a macrotask gap
  // so the browser can paint and process input between chunks.
  const yieldToMain = () => new Promise(resolve => setTimeout(resolve, 0));
  async function runChunked(items, task, chunkSize = 1) {
    for (let i = 0; i < items.length; i += chunkSize) {
      for (let j = i; j < Math.min(i + chunkSize, items.length); j++) task(items[j], j);
      if (i + chunkSize < items.length) await yieldToMain();
    }
  }
  // Split prepareMetrics into batches so the main thread stays responsive
  // even with hundreds of processes.
  const processes = data.processes;
  const prepareBatchSize = Math.max(1, Math.floor(processes.length / 8) || 1);
  await runChunked(processes, prepareMetrics, prepareBatchSize);
  const systems = data.merged_system ? [data.merged_system] : data.systems;
  await runChunked(systems, setupSegment, 1);
  setupChartFullscreen();
  await yieldToMain();
  const monitors = document.querySelectorAll('.pid-monitor');
  await runChunked(monitors, setupPidMonitor, 1);
  // Session note: display and edit (editing only in app iframe via postMessage).
  (function setupSessionNote() {
    const section = document.getElementById('session-note');
    if (!section) return;
    let note = section.dataset.note || '';
    const inApp = window.parent !== window;
    if (!note && !inApp) return; // Standalone without note: keep hidden.
    section.hidden = false;
    let details = section.querySelector('details');
    if (!details) {
      details = document.createElement('details');
      details.open = true;
      section.appendChild(details);
    }
    let summary = details.querySelector('summary');
    if (!summary) {
      summary = document.createElement('summary');
      summary.textContent = '备注';
      details.appendChild(summary);
    }
    const staticDiv = details.querySelector('.note-static');
    if (staticDiv) staticDiv.remove();
    const body = document.createElement('div');
    body.className = 'note-body';
    details.appendChild(body);
    let pending = null;
    let pendingTimer = null;
    function clearPending() {
      if (pendingTimer) { clearTimeout(pendingTimer); pendingTimer = null; }
      pending = null;
    }
    window.addEventListener('message', event => {
      if (event.source !== window.parent || !pending || !event.data || typeof event.data !== 'object') return;
      if (event.data.type === 'session-note-saved') {
        const handler = pending; clearPending();
        note = String(event.data.note || '');
        handler.onSuccess();
      } else if (event.data.type === 'session-note-error') {
        const handler = pending; clearPending();
        handler.onError(String(event.data.error || '保存失败'));
      }
    });
    function renderDisplay() {
      body.replaceChildren();
      if (note) {
        const text = document.createElement('div');
        text.className = 'note-text';
        text.textContent = note;
        body.appendChild(text);
      }
      if (inApp) {
        const bar = document.createElement('div');
        bar.className = 'note-actions';
        const edit = document.createElement('button');
        edit.className = 'secondary';
        edit.textContent = note ? '编辑备注' : '添加备注';
        edit.addEventListener('click', renderEditor);
        bar.appendChild(edit);
        body.appendChild(bar);
      }
    }
    function renderEditor() {
      body.replaceChildren();
      const area = document.createElement('textarea');
      area.className = 'note-editor';
      area.value = note;
      area.rows = 4;
      area.maxLength = 4000;
      area.setAttribute('aria-label', '备注内容');
      body.appendChild(area);
      const bar = document.createElement('div');
      bar.className = 'note-actions';
      const save = document.createElement('button');
      save.textContent = '保存';
      const cancel = document.createElement('button');
      cancel.className = 'secondary';
      cancel.textContent = '取消';
      const status = document.createElement('span');
      status.className = 'note-status';
      bar.append(save, cancel, status);
      body.appendChild(bar);
      area.focus();
      cancel.addEventListener('click', renderDisplay);
      save.addEventListener('click', () => {
        if (pending) return;
        save.disabled = true;
        cancel.disabled = true;
        status.textContent = '保存中…';
        pending = {
          onSuccess: renderDisplay,
          onError: message => {
            save.disabled = false;
            cancel.disabled = false;
            status.textContent = message;
          },
        };
        pendingTimer = setTimeout(() => {
          if (!pending) return;
          const handler = pending; clearPending();
          handler.onError('保存超时，请重试');
        }, 30000);
        window.parent.postMessage({ type: 'session-note-save', note: area.value }, '*');
      });
    }
    renderDisplay();
  })();
  function resizeVisible(root=document) {
    instances.forEach((state, node) => {
      if (!root.contains(node) || !node.getClientRects().length || !node.clientWidth) return;
      if (state.chart) state.chart.resize();
      else activate(node, state);
    });
  }
  document.querySelectorAll('details').forEach(details => {
    details.addEventListener('toggle', () => {
      if (details.open) requestAnimationFrame(() => resizeVisible(details));
    });
  });
  let resizeFrame;
  function scheduleResize() {
    cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => resizeVisible());
  }
  window.addEventListener('resize', scheduleResize);
  // The embedding app toggles the iframe between inline and fullscreen via CSS;
  // that size change may not fire a native resize inside the iframe, so the app
  // notifies us explicitly. Debounce in case multiple messages arrive quickly.
  window.addEventListener('message', event => {
    if (event.source !== window.parent || !event.data || typeof event.data !== 'object') return;
    if (event.data.type === 'report-resize') scheduleResize();
  });
  let printClosed = [];
  window.addEventListener('beforeprint', () => {
    printClosed = [...document.querySelectorAll('details:not([open])')];
    printClosed.forEach(details => { details.open = true; });
    resizeVisible();
  });
  window.addEventListener('afterprint', () => {
    printClosed.forEach(details => { details.open = false; });
    printClosed = [];
    requestAnimationFrame(() => resizeVisible());
  });
})();