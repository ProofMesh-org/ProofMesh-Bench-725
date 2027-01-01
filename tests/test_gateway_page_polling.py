"""Offline tests of both shipped inline scripts with deferred fetch and a fake clock."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

BENCH_DIR = Path(__file__).resolve().parents[1] / "contracts" / "bench-1227"
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from _gateway_pages import MONITOR_HTML  # noqa: E402
from _public_board_page import PUBLIC_BOARD_HTML  # noqa: E402


NODE = shutil.which("node")
CHECK = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const [monitor, board] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const settle = () => new Promise(resolve => setImmediate(resolve));
function load(source) {
  let now = 0, next = 0;
  const timers = new Map(), requests = [], elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, {
      style:{}, dataset:{}, value:'', textContent:'', innerHTML:'',
      classList:{toggle(){}}, addEventListener(){}, querySelectorAll(){return [];},
    });
    return elements.get(id);
  };
  function schedule(fn, ms, repeat) {
    timers.set(++next, {fn, at:now + ms, period:repeat ? ms : 0});
    return next;
  }
  async function advance(ms) {
    const stop = now + ms;
    while (true) {
      const job = [...timers].sort((a,b) => a[1].at - b[1].at)[0];
      if (!job || job[1].at > stop) break;
      const [id, x] = job;
      now = x.at;
      if (x.period) x.at += x.period;
      else timers.delete(id);
      x.fn();
      await settle();
    }
    now = stop;
  }
  const fetch = (url, options) => new Promise((resolve, reject) => {
    // Intentionally allow late replies after abort to verify stale guards.
    requests.push({url, signal:options.signal, reject,
      reply:(value, ok=true) => resolve({ok, json:() => value})});
  });
  vm.runInNewContext(source, {
    AbortController, fetch,
    document:{getElementById:get, querySelectorAll:()=>[], documentElement:get('root')},
    localStorage:{getItem:()=>null}, window:{addEventListener(){}},
    setInterval:(fn, ms)=>schedule(fn,ms,true),
    setTimeout:(fn, ms)=>schedule(fn,ms,false),
    clearTimeout:id=>timers.delete(id),
  });
  return {get, advance, calls:path=>requests.filter(x=>x.url===path)};
}

async function test() {
  const m = load(monitor), p = load(board);
  const overview = () => m.calls('/api/blackboard'), probe = () => m.calls('/api/probe');
  const published = () => p.calls('/api/public-board');
  const monitorData = n => ({ok:true, overview:{total_formal_cards:n}});
  const publicData = n => ({ok:true, summary:{total_formal_cards:n}});
  const count = () => m.get('kb-total-pill').textContent;
  const publicCount = () => p.get('kpi-total').textContent;

  overview()[0].reply(monitorData(18));
  await settle();
  assert.match(count(), /^18 /, 'first paint must not wait on the probe');
  await m.advance(14063);
  assert.equal(overview().length, 2);
  assert.equal(probe().length, 1);
  probe()[0].reply({ok:true, status:'ok', risk_audit:{pending_total:7}, anomalies:[]});
  await settle();
  assert.match(m.get('risk-badge').textContent, /7/);
  overview()[1].reply(monitorData(19));
  await settle();
  assert.match(count(), /^19 /);
  await m.advance(937);
  overview()[2].reply({}, false);
  probe()[1].reject(new Error('offline'));
  await settle();
  assert.match(count(), /^19 /);
  assert.match(m.get('risk-badge').textContent, /7/);
  assert.equal(m.get('health-dot').className, 'dot warn');
  await m.advance(5000);
  overview()[3].reply(monitorData(20));
  await settle();
  assert.match(count(), /^20 /);
  assert.equal(m.get('health-dot').className, 'dot warn');
  await m.advance(40000);
  assert.equal(probe()[2].signal.aborted, true);
  probe().at(-1).reply({ok:true, status:'ok', risk_audit:{pending_total:8}, anomalies:[]});
  overview().at(-1).reply(monitorData(21));
  await settle();
  probe()[2].reply({ok:true, status:'warn', risk_audit:{pending_total:9}, anomalies:[]});
  await settle();
  assert.match(count(), /^21 /);
  assert.match(m.get('risk-badge').textContent, /8/);
  assert.equal(m.get('health-dot').className, 'dot ok');
  await m.advance(5000);
  probe().at(-1).reply({ok:false, status:'critical', risk_audit:{pending_total:12},
    anomalies:[{severity:'critical', message:'disk alert'}]});
  await settle();
  assert.match(m.get('risk-badge').textContent, /12/);
  assert.match(m.get('probe-anomalies').innerHTML, /disk alert/);
  assert.equal(m.get('probe-pill').textContent, 'critical');
  assert.equal(m.get('probe-pill').className, 'badge err');
  assert.equal(m.get('health-dot').className, 'dot warn');
  await m.advance(5000);
  probe().at(-1).reply({ok:false, status:'critical'});
  await settle();
  assert.match(m.get('risk-badge').textContent, /12/);
  assert.match(m.get('probe-anomalies').innerHTML, /disk alert/);

  await p.advance(18563);
  assert.equal(published().length, 1, 'slow public page must skip the 10s tick');
  published()[0].reply(publicData(30));
  await settle();
  assert.equal(publicCount(), '30');
  assert.equal(p.get('live-dot').className, 'live-dot');
  await p.advance(1437);
  let finishBody;
  published()[1].reply(new Promise(resolve => { finishBody = resolve; }));
  await settle();
  await p.advance(29999);
  assert.equal(published().length, 2);
  assert.equal(published()[1].signal.aborted, false);
  await p.advance(1);
  assert.equal(published()[1].signal.aborted, true, 'deadline covers response.json');
  assert.equal(publicCount(), '30');
  assert.equal(p.get('live-dot').className, 'live-dot err');
  await p.advance(10000);
  assert.equal(published().length, 3);
  published()[2].reply(publicData(31));
  await settle();
  finishBody(publicData(29));
  await settle();
  assert.equal(publicCount(), '31', 'late response must not roll the board back');
  assert.equal(p.get('live-dot').className, 'live-dot');
  await p.advance(10000);
  published()[3].reply({ok:false});
  await settle();
  assert.equal(publicCount(), '31');
  assert.equal(p.get('live-dot').className, 'live-dot err');
}
test().catch(e=>{console.error(e); process.exitCode = 1;});
"""


@unittest.skipUnless(NODE, "Node.js required for offline browser-script tests")
class GatewayPagePollingTests(unittest.TestCase):
    def test_slow_polling_and_late_replies(self) -> None:
        scripts = [html.split("<script>", 1)[1].split("</script>", 1)[0]
                   for html in (MONITOR_HTML, PUBLIC_BOARD_HTML)]
        result = subprocess.run(
            [NODE, "-e", CHECK], input=json.dumps(scripts), timeout=15,
            encoding="utf-8", capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
