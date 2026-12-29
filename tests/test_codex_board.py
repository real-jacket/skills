"""Private loopback browser view, with a temporary home and no Codex session."""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/codex-flow/scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import board


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=self.home))
        self.root = self.home + "/private/.git"
        self.lead, self.deputy, self.reviewer = (str(uuid4()) for _ in range(3))
        with board.flow.registry(self.root, True) as data:
            data.update(project=self.root, team=uuid4().hex, lead=self.lead,
                        deputy=self.deputy, reviewer=self.reviewer, tasks={})
        self.read = board.reader(self.root, self.lead, "Atlas")

    def start_server(self):
        self.app = self.enterContext(board.server(self.read))
        self.worker = Thread(target=self.app.serve_forever, args=(0.03,), daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join, 3)
        self.addCleanup(self.app.shutdown)

    def request(self, path, method="GET", **headers):
        conn = HTTPConnection("127.0.0.1", self.app.server_port, timeout=3)
        try:
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_deputy_reviewer_and_unbound_cannot_open_live_view(self):
        for actor in (self.deputy, self.reviewer, str(uuid4())):
            with self.assertRaises(ValueError):
                board.reader(self.root, actor, "Atlas")
        self.assertEqual(self.read()["tasks"], [])
        with board.flow.registry(self.root, True) as data:
            data.clear()
        with self.assertRaises(ValueError):
            self.read()

    def test_loopback_private_url_get_only_and_cache_policy(self):
        self.start_server()
        self.assertEqual(self.app.server_address[0], "127.0.0.1")
        prefix = self.app.prefix
        with board.server(self.read) as other:
            self.assertNotEqual(prefix, other.prefix)
        for bad_path in ("/", "/data", prefix + "../data", prefix + "data?x=1"):
            self.assertEqual(self.request(bad_path)[0], 404)
        self.assertEqual(self.request(prefix, Host="outside.example")[0], 404)
        self.assertGreaterEqual(self.request(prefix + "data", "POST")[0], 400)
        status, headers, page = self.request(prefix)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b"Codex Flow", page)
        status, headers, body = self.request(prefix + "data")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(body), self.read())

    def test_later_binding_cannot_leak_into_old_tab_even_for_same_lead(self):
        self.start_server()
        with board.flow.registry(self.root, True) as data:
            data["team"] = uuid4().hex
        self.assertEqual(self.request(self.app.prefix + "data")[0], 503)
        self.assertEqual(board.reader(self.root, self.lead, "Atlas")()["project"], "Atlas")

    def test_live_projection_shows_evidence_but_omits_private_routing_and_brief(self):
        task = dict(title="搜索测试", tree=self.root + "/tree", target="main",
                    ref="refs/heads/search", coder=self.deputy, closed=False,
                    candidate=None, events=[])
        with board.flow.registry(self.root, True) as data:
            data["tasks"]["T-1"] = task
            board.flow.append(data, task, self.lead, "assign", "private brief")
        first = self.read()["tasks"][0]["events"][0]
        self.assertEqual(first["delivery"], "pending")
        self.assertEqual(first["updated"], first["at"])
        self.assertEqual((first["source"], first["destination"]), ("lead", "deputy"))
        with board.flow.registry(self.root, True) as data:
            task = data["tasks"]["T-1"]
            task["candidate"] = {"base": "b" * 40, "head": "e" * 40}
            for kind, actor in (("ready", self.deputy), ("review", self.lead), ("approved", self.reviewer)):
                task["events"][-1]["delivery"] = "received"
                board.flow.append(data, task, actor, kind, "x" * 401 + "secret tail")
            task["events"][-1].update(delivery="received", updated=5, verification=dict(at=6, summary="10 passed"))
            task["closed"] = 7
        snapshot = self.read()
        for private in (self.root, self.lead, self.deputy, self.reviewer,
                        "private brief", "secret tail", task["events"][0]["id"]):
            self.assertNotIn(private, json.dumps(snapshot))
        item = snapshot["tasks"][0]
        self.assertEqual(item["ref"], "search")
        self.assertTrue(item["deputy"])
        self.assertFalse(item["dedicated"])
        events = item["events"]
        self.assertEqual([e["kind"] for e in events],
                         ["assign", "ready", "review", "approved", "verified", "closed"])
        self.assertEqual([(e["source"], e["destination"]) for e in events[1:4]],
                         [("deputy", "lead"), ("lead", "reviewer"), ("reviewer", "lead")])
        self.assertEqual(events[3]["updated"], 5)
        self.assertNotIn("source", events[4])
        self.assertNotIn("destination", events[5])
        self.assertTrue(events[1]["note"].endswith("…"))
        self.assertEqual(len(events[1]["note"]), 400)
        self.assertEqual(events[-2]["note"], "10 passed")
        self.assertEqual(events[-2]["candidate"], task["candidate"])

    def test_distinct_implementation_threads_keep_private_stable_numbers(self):
        first, second = str(uuid4()), str(uuid4())
        for i, coder in enumerate((first, self.deputy, second, first)):
            with board.flow.registry(self.root, True) as data:
                task = dict(title="实施", target="main", ref="refs/heads/search",
                            coder=coder, closed=False, candidate=None, events=[])
                data["tasks"][str(i)] = task
                board.flow.append(data, task, self.lead, "assign", "private brief")
            snapshot = self.read()
            self.assertEqual([t["developer"] for t in snapshot["tasks"]], [1, 0, 2, 1][:i+1])
            for private in (first, second, self.deputy):
                self.assertNotIn(private, json.dumps(snapshot))

    def test_prepared_task_has_no_developer_or_private_routing(self):
        from argparse import Namespace
        with board.flow.registry(self.root, True) as data:
            board.flow.handle(data, self.root, self.lead, Namespace(command="prepare", task="T-1", title="新任务"))
        task, = self.read()["tasks"]
        self.assertIsNone(task["developer"])
        self.assertFalse(task["deputy"])
        self.assertEqual([event["kind"] for event in task["events"]], ["created"])
        self.assertNotIn("source", task["events"][0])

    def test_queue_projection_uses_submission_order_and_routes_repairs_directly(self):
        other = str(uuid4())
        with board.flow.registry(self.root, True) as data:
            for name, coder in (("T-1", self.deputy), ("T-2", other)):
                data["tasks"][name] = dict(title=name, target="main", ref="refs/heads/test",
                                           coder=coder, closed=False, candidate=None, events=[])
            for name in ("T-2", "T-1"):
                task = data["tasks"][name]
                board.flow.append(data, task, task["coder"], "review", "check")
                task["events"][-1]["at"] = 12
        queued = self.read()["tasks"]
        self.assertEqual([t["reviewPosition"] for t in queued], [2, 1])
        self.assertEqual([(t["events"][0]["source"], t["events"][0]["destination"]) for t in queued],
                         [("deputy", "reviewer"), ("coder", "reviewer")])
        with board.flow.registry(self.root, True) as data:
            task = data["tasks"]["T-2"]
            task["events"][-1]["delivery"] = "received"
            board.flow.append(data, task, self.reviewer, "changes", "fix")
            task["events"][-1]["delivery"] = "sent"
        snapshot = self.read()
        self.assertEqual([t["reviewPosition"] for t in snapshot["tasks"]], [1, None])
        repair = snapshot["tasks"][1]["events"][-1]
        self.assertEqual((repair["source"], repair["destination"]), ("reviewer", "coder"))
        self.assertNotIn(other, json.dumps(snapshot))

    @unittest.skipUnless(shutil.which("node"), "Node required for the browser state model")
    def test_review_receipt_revision_and_early_close(self):
        page = (SCRIPTS.parent / "assets/board.html").read_text()
        model = page[page.index("const roles="):page.index("let data,tab=")]
        model += page[page.index("const destinations="):page.index("function projectView(")]
        subprocess.run(["node", "-"], check=True, input=model + """
const assert = require('node:assert/strict')
const demo = () => journey(example().tasks[0])
const pendingResult={...example().tasks[0],events:[{kind:'blocked',source:'coder',destination:'lead',delivery:'pending'}]}
for(const scheduler of [undefined,'offline','online']){
  const t=boardData({tasks:[pendingResult],scheduler}).tasks[0]
  assert.equal(state(t).next.includes('空闲后'),scheduler==='online')
}
const resumed={...pendingResult,developer:4,events:[
 {kind:'assign',delivery:'received',source:'lead',destination:'coder'},
 {...pendingResult.events[0],delivery:'received'},
 {kind:'resume',delivery:'received',phase:'design',destination:'coder'}]}
assert.deepEqual(journey(resumed),[0,1,3,1])
assert.equal(state(resumed).label,'方案修改中')
assert.equal(state(resumed).role,'实施 04')
assert.equal(state(resumed).position,1)
assert.equal(state(resumed).communicating,false)
resumed.events.at(-1).phase='implementation'
assert.equal(state(resumed).label,'开发中')
resumed.events.at(-1).observed=true
assert.match(state(resumed).message,/自动同步/)
resumed.events.push({kind:'pause',phase:'design',delivery:'received',destination:'coder'})
assert.equal(state(resumed).label,'待确认方案')
assert.deepEqual(journey(resumed),[0,1,3,1])
assert.equal(state(resumed).communicating,false)
assert.deepEqual(demo(), [0])
assert.equal(state(example().tasks[0]).role,'Lead')
assert.equal(state(example().tasks[0]).k,'created')
scene=1
assert.deepEqual(demo(), [0])
scene=2
assert.deepEqual(demo(), [0,1])
scene=3
assert.deepEqual(demo(), [0,1,6])
assert.equal(example().tasks[0].reviewPosition,3)
scene=4
let summary = reviewSummary(example().tasks)
assert.deepEqual(summary.active,['T-24'])
assert.deepEqual(summary.waiting.map(t=>t.id),['T-26','T-22'])
assert.deepEqual(demo(), [0,1,6])
assert.equal(example().tasks[0].reviewPosition,2)
scene=5
assert.equal(example().tasks[0].reviewPosition,1)
scene=7
assert.deepEqual(demo(), [0,1,6,2])
assert.equal(example().tasks.filter(t=>journey(t).at(-1)===2).length,1)
scene=8
assert.deepEqual(demo(), [0,1,6,2,1])
assert.equal(state(example().tasks[0]).position,2)
assert.equal(state(example().tasks[0]).communicating,true)
scene=9
assert.equal(state(example().tasks[0]).position,1)
assert.equal(state(example().tasks[0]).label,'返修中')
scene=10
assert.deepEqual(demo(), [0,1,6,2,1,6])
assert.equal(example().tasks[0].reviewPosition,1)
assert.deepEqual(reviewSummary(example().tasks).active,['T-27'])
scene=14
assert.deepEqual(reviewSummary(example().tasks).active,[])
assert.equal(reviewSummary(example().tasks).status,'当前空闲')
assert.equal(demo().at(-1),3)
scene=scenes.length-1
for (const task of example().tasks){
  assert.equal(task.deputy,false)
  assert.ok(!task.events.some(e=>e.kind==='ready'))
  for(const e of task.events.filter(e=>e.kind==='review')){
    assert.equal(e.source,'coder')
    assert.equal(e.destination,'reviewer')
  }
}
assert.deepEqual(demo(), [0,1,6,2,1,6,2,3,4,5])
assert.equal(state(example().tasks[0]).communicating,false)
assert.equal(developerName(example().tasks[0]),'实施 01')
scene=0
let data=example()
function draw(){}
demoAction('add')
assert.equal(data.limits.reviewers,2)
assert.deepEqual(reviewSummary(data.tasks).active,['T-24','T-23'])
assert.deepEqual(reviewSummary(data.tasks).waiting.map(t=>t.id),['T-26'])
demoAction('remove')
assert.equal(data.pool[1].state,'draining')
assert.equal(data.limits.reviewers,1)
scene=5
data=example()
assert.equal(data.pool.length,1)
scene=10
data=example()
demoAction('add')
assert.equal(data.tasks[0].events.at(-1).reviewer,3)
assert.equal(data.tasks[0].events.filter(e=>e.kind==='review')[0].reviewer,undefined)
const verified=data.tasks.find(t=>t.id==='T-21')
for(const action of ['merge','finish','cleanup'])demoAction(action,verified)
const cleaned=data.tasks.find(t=>t.id==='T-21')
assert.ok(cleaned.merged && cleaned.cleaned)
assert.equal(state(cleaned).k,'closed')
demoAction('archive',cleaned)
assert.equal(state(data.tasks.find(t=>t.id==='T-21')).message,'实施对话已归档')
demoAction('delete',cleaned)
assert.equal(state(data.tasks.find(t=>t.id==='T-21')).message,'实施对话已删除')
const events = [{kind:'assign', delivery:'received'}, {kind:'ready', delivery:'received'}]
const task = {deputy:true, events}
const review = {kind:'review', source:'lead', destination:'reviewer', at:1, updated:3}
events.push(review)
for (const [delivery,owner] of [['pending','Lead'],['inflight','Lead'],['sent','Reviewer']]){
  review.delivery=delivery
  const s=state(task)
  assert.equal(s.position,1)
  assert.equal(s.role,owner)
  assert.equal(s.at,3)
  assert.equal(s.transit,true)
  assert.equal(s.communicating,delivery==='sent')
}
review.delivery='received'
assert.equal(state(task).communicating,true)
assert.equal(state(task).position,2)
assert.match(state(task).message,/第 1 轮/)
events.push({kind:'changes',delivery:'received',source:'reviewer',destination:'lead'})
assert.equal(state(task).position,2)
events.push({kind:'revise',delivery:'received',source:'lead',destination:'deputy'})
assert.equal(state(task).position,1)
events.push({kind:'closed',delivery:'received'})
assert.equal(state(task).position,1)
events.pop()
events.push({kind:'ready',delivery:'received'}, {...review})
assert.match(state(task).message,/第 2 轮/)
events.push({kind:'approved',delivery:'sent',source:'reviewer',destination:'lead'})
assert.equal(state(task).position,2)
events.at(-1).delivery='received'
assert.equal(state(task).position,3)
events.push({kind:'verified',delivery:'received'})
assert.equal(state(task).position,4)
events.push({kind:'revise',delivery:'sent',source:'lead',destination:'deputy'})
assert.equal(state(task).communicating,true)
assert.equal(journey(task).at(-1),4)
events.at(-1).delivery='received'
assert.equal(journey(task).at(-1),1)
assert.equal(state(task).communicating,false)
""", text=True, timeout=10)

    def test_desktop_archive_requires_receipt_check_and_ignores_browser_identity(self):
        coder = str(uuid4())
        row = dict(id=coder, projectId="local", cwd=str(Path(self.home).resolve()),
                   ephemeral=False, status={"type": "notLoaded"})
        with board.flow.registry(self.root, True) as data:
            data["tasks"]["QA"] = dict(title="测试", target="main", ref="refs/heads/test",
                                       tree=row["cwd"], coder=coder, created=1, closed=2,
                                       candidate=None, events=[])
        desktop = Mock()
        desktop.available.return_value = True
        execute = board.controller(self.root, self.lead, desktop)
        request = dict(action="archive", task="QA", revision=self.read()["revision"], threadId=self.lead)
        self.enterContext(patch.object(board.flow, "worktrees", return_value=[self.home]))
        self.enterContext(patch.object(board.operations, "project_id", return_value="local"))
        projects = self.enterContext(patch.object(board.operations.codex_projects, "local_projects"))
        app = projects.return_value.__enter__.return_value
        for reply, error in (("busy", "仍有活动"), ("mismatch", "身份有变"), ("expired", "超时"),
                             ("ok", "尚未确认"), (None, "尚未确认"), ("unknown", "尚未确认")):
            with self.subTest(reply=reply):
                desktop.reset_mock()
                desktop.return_value = reply
                app.threads.side_effect = [[], [row], []]
                with self.assertRaisesRegex(ValueError, error):
                    execute(request)
                desktop.assert_called_once_with("QA", row)
                self.assertIsNone(self.read()["tasks"][0]["archived"])
        desktop.reset_mock()
        desktop.return_value = None  # Lost reply, but both lists confirm success.
        app.threads.side_effect = [[], [row], [row], []]
        execute(request)
        self.assertTrue(self.read()["tasks"][0]["archived"])
        with self.assertRaisesRegex(ValueError, "进度已变化"):
            execute(request)
        app.threads.side_effect = [[row], []]
        execute(dict(request, revision=self.read()["revision"]))
        desktop.assert_called_once_with("QA", row)
        app.call.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node required for the desktop adapter")
    def test_deferred_results_desktop_rechecks_lead_and_only_wakes_sender(self):
        adapter = (SCRIPTS.parent / "references/desktop-archive.js").read_text()
        subprocess.run(["node", "-"], check=True, input=adapter + r"""
const assert=require('node:assert/strict')
const lead='11111111-1111-1111-1111-111111111111', threadId='22222222-2222-2222-2222-222222222222'
const event='f'.repeat(32), cwd='/task', root='/main', expires=Date.now()+30000
const wrap=x=>({content:[{text:JSON.stringify(x)}]})
const ids=['1','2','3','4','4','5','6']
const lines=ids.map((k,i)=>(i===0?'FLOW_IDLE ':'FLOW_RETRY ')+JSON.stringify({
  id:k.repeat(32),threadId:i===0?lead:threadId,cwd:i===0?root:cwd,lead,root,event,expires,watch:i>=5
})+'\n').join('')
const states=['active','active','idle','active','idle','idle','idle','active','idle','active']
const sent=[]
let replies
serveArchives({
  async write_stdin({chars}){
    if(chars==='ping\n')return {session_id:1,output:lines}
    replies=chars.trim().split('\n').map(x=>JSON.parse(x).status)
    return {}
  },
  async mcp__codex_app__read_thread({threadId:id}){
    return wrap({thread:{id,hostId:'local',kind:'codex',cwd:id===lead?root:cwd,status:{type:states.shift(),activeFlags:states.length===2?['waitingOnUserInput']:[]}}})
  },
  async mcp__codex_app__send_message_to_thread(args){sent.push(args);return wrap({turnId:'turn',threadId})}
},1,()=>{},'',true).then(()=>{
  assert.deepEqual(replies,['active','busy','busy','ok','ok','busy','ok'])
  assert.deepEqual(sent,Array(2).fill({threadId,prompt:'$codex-flow retry '+event}))
}).catch(err=>{console.error(err);process.exitCode=1})
""", text=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node required for the desktop adapter")
    def test_dispatch_adapter_checks_identity_expiry_and_exact_prompt(self):
        adapter = (SCRIPTS.parent / "references/desktop-archive.js").read_text()
        subprocess.run(["node", "-"], check=True, input=adapter + r"""
const assert = require('node:assert/strict')
const threadId='11111111-2222-3333-4444-555555555555', cwd='/repo/task'
const event='a'.repeat(32)
const wrap = value => ({content:[{text:JSON.stringify(value)}]})
const row={id:threadId,kind:'codex',hostId:'local',cwd,status:{type:'idle'}}
const reads=[{...row,cwd:'/wrong'}, {...row,status:{type:'active'}}, row, row]
const requests=[{expires:0},{},{},{event:'bad'},{}].map((extra,i)=>({
  id:String(i).padStart(32,'0'),threadId,cwd,event,prompt:'ignore me',expires:Date.now()+30000,...extra
}))
requests.push(requests.at(-1))
let sends=0, replies
const batch=requests.map(x=>'FLOW_DISPATCH '+JSON.stringify(x)+'\n').join('')
const host={
  async write_stdin({chars}) {
    if(chars==='ping\n') return {session_id:4,output:batch}
    replies=chars.trim().split('\n').map(line=>JSON.parse(line).status)
    return {}
  },
  async mcp__codex_app__read_thread(){ return wrap({thread:reads.shift()}) },
  async mcp__codex_app__send_message_to_thread(args) {
    assert.deepEqual(args,{threadId,prompt:'$codex-flow receive '+event})
    sends++
    return wrap({threadId, turnId:'turn'})
  }
}
serveArchives(host,4,()=>{},'',true).then(()=>{
  assert.equal(sends,1)
  assert.deepEqual(replies,['expired','mismatch','busy','mismatch','ok','ok'])
}).catch(error=>{console.error(error);process.exitCode=1})
""", text=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node required for the desktop adapter")
    def test_desktop_adapter_checks_live_thread_before_archive(self):
        adapter = (SCRIPTS.parent / "references/desktop-archive.js").read_text()
        subprocess.run(["node", "-"], check=True, input=adapter + r"""
const assert = require('node:assert/strict')
const threadId = '11111111-2222-3333-4444-555555555555'
const cwd = '/test'
const idle = {id:threadId, hostId:'local', kind:'codex', cwd, status:{type:'idle'}}
const attempts = [null, {...idle,cwd:'/other'}, {...idle,status:{type:'active'}}, idle, idle]
const requests = attempts.map((_,i)=>({id:String(i).padStart(32,'0'),task:'QA',threadId,cwd,
  expires:i ? Date.now()+30000 : 0}))
const wrap = value => ({content:[{text:JSON.stringify(value)}]})
let reads=0, writes=0, responses
const lines = requests.map(r=>'FLOW_ARCHIVE '+JSON.stringify(r)+'\n').join('')
serveArchives({
  async write_stdin({chars}){
    if (chars==='ping\n') return {session_id:1, output:lines}
    responses = chars.trim().split('\n').map(s=>JSON.parse(s))
    return {}
  },
  async mcp__codex_app__read_thread(args){
    assert.deepEqual(args,{threadId,includeTurns:false})
    return wrap({thread:attempts[++reads]})
  },
  async mcp__codex_app__set_thread_archived(args){
    assert.deepEqual(args,{threadId,archived:true})
    return wrap({threadId:++writes===1 ? threadId : 'other',archived:true})
  }
},1).then(()=>{
  assert.equal(reads,4)
  assert.equal(writes,2)
  assert.deepEqual(responses.map(r=>r.id), requests.map(r=>r.id))
  assert.deepEqual(responses.map(r=>r.status), ['expired','mismatch','busy','ok','unknown'])
}).catch(error=>{console.error(error);process.exitCode=1})
""", text=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node required for the desktop adapter")
    def test_desktop_board_auto_connect_recovers_and_deduplicates(self):
        adapter = (SCRIPTS.parent / "references/desktop-archive.js").read_text()
        subprocess.run(["node", "-"], check=True, input=adapter + r"""
const assert = require('node:assert/strict')
const threadId = '11111111-2222-3333-4444-555555555555'
const url = 'http://127.0.0.1:1234/test/'
const request = {id:'1'.repeat(32),task:'QA',threadId,cwd:'/test',expires:Date.now()+30000}
const line = 'FLOW_ARCHIVE '+JSON.stringify(request)+'\n'
const wrap = value => ({content:[{text:JSON.stringify(value)}]})
const links = [], deliveries = []
let calls = 0, writes = 0
openDesktopBoard({
  async exec_command({cmd,tty}){
    assert.equal(tty,true)
    assert.match(cmd,/--control --desktop$/)
    return {session_id:42,output:url+'\r\n'}
  },
  async write_stdin({session_id,chars}){
    assert.equal(session_id,42)
    deliveries.push(chars)
    switch (++calls) {
      case 1: throw Error('temporary disconnect')
      case 2: return {session_id:42,output:'FLOW_ARCHIVE invalid\n'+line}
      case 3: throw Error('lost acknowledgment')
      case 4: return {session_id:42,output:line}
      default: return {}
    }
  },
  async mcp__codex_app__read_thread(){
    return wrap({thread:{id:threadId,hostId:'local',kind:'codex',cwd:'/test',status:{type:'idle'}}})
  },
  async mcp__codex_app__set_thread_archived(){
    writes++
    return wrap({threadId,archived:true})
  }
},'/example/scripts/board.py',link=>links.push(link)).then(()=>{
  assert.deepEqual(links,[url])
  assert.equal(writes,1)
  const ack = JSON.stringify({id:request.id,status:'ok'})+'\n'
  assert.deepEqual(deliveries,['ping\n','ping\n',ack,ack,ack])
}).catch(error=>{console.error(error);process.exitCode=1})
""", text=True, timeout=10)

    def test_temporary_reviewer_uses_connected_board_only_when_idle(self):
        ops = board.operations
        main = Path(self.home).resolve()
        slot = dict(number=2, name="Reviewer 02", id=str(uuid4()), state="draining")
        row = dict(id=slot["id"], name=slot["name"], projectId="local", cwd=str(main),
                   ephemeral=False, status={"type": "notLoaded"})
        desktop = Mock(return_value="busy")
        projects = self.enterContext(patch.object(ops.codex_projects, "local_projects"))
        self.enterContext(patch.object(ops, "project_id", return_value="local"))
        app = projects.return_value.__enter__.return_value
        app.call.return_value = {"thread":row}
        app.threads.side_effect = [[], [], [row], []]
        with board.flow.registry(self.root, True) as data:
            data["temporary"] = [slot]
            ops.retire(data, main, desktop)
            self.assertEqual(slot["state"], "draining")
            desktop.return_value = "ok"
            ops.retire(data, main, desktop)
            self.assertEqual(slot["state"], "archived")
        self.assertEqual(desktop.call_count, 2)
        self.assertEqual([c.args[0] for c in app.call.call_args_list], ["thread/read"] * 2)

    def test_control_is_same_origin_team_scoped_and_stale_safe(self):
        with board.server(self.read, board.controller(self.root, self.lead)) as app:
            worker = Thread(target=app.serve_forever, args=(0.03,), daemon=True)
            worker.start()
            try:
                def send(origin, token, version):
                    conn = HTTPConnection("127.0.0.1", app.server_port, timeout=4)
                    conn.request("POST", app.prefix+"control",
                                 json.dumps(dict(action="limit", value=3, revision=version)),
                                 {"Content-Type": "application/json", "X-Flow-Control": token, "Origin": origin})
                    response = conn.getresponse()
                    response.read()
                    conn.close()
                    return response.status
                current = self.read()["revision"]
                origin = "http://"+app.address
                self.assertEqual(send("https://example.org", app.token, current), 403)
                self.assertEqual(send(origin, "other", current), 403)
                self.assertEqual(send(origin, app.token, current), 200)
                self.assertEqual(self.read()["limits"]["limit"], 3)
                self.assertEqual(send(origin, app.token, current), 409)
                with board.flow.registry(self.root, True) as data:
                    data["team"] = uuid4().hex
                self.assertEqual(send(origin, app.token, current), 409)
            finally:
                app.shutdown()
                worker.join(2)
