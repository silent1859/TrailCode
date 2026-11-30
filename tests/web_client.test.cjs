const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const source = readFileSync(join(__dirname, '../web/index.html'), 'utf8').split('<script>')[1].split('</script>')[0];

class Element {
  constructor() { this.children = []; this.value = ''; this.textContent = ''; this.hidden = false; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  click() { return this.onclick?.({target:this}); }
}

async function page(snapshot, submit) {
  const elements = new Map(), storage = new Map([['trailcode.session', 'session-1'], ['trailcode.sessions', '["session-1"]']]);
  const requests = [];
  class EventSource {
    constructor(url) { this.url = url; this.closed = false; }
    close() { this.closed = true; }
  }
  const sandbox = {
    document: {getElementById:id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); }, createElement:() => new Element()},
    localStorage: {getItem:key => storage.get(key) ?? null, setItem:(key,value) => storage.set(key,value), removeItem:key => storage.delete(key)},
    EventSource, setInterval:() => {}, crypto:require('node:crypto').webcrypto,
    fetch:async (path, options) => {
      requests.push({path, body:options?.body ? JSON.parse(options.body) : undefined});
      const result = path.endsWith('/messages') ? await submit(requests.at(-1)) : path.includes('/approvals/') ? {accepted:true} : snapshot;
      return {ok:true, json:async () => result};
    }
  };
  const context = vm.createContext(sandbox);
  vm.runInContext(source, context);
  await new Promise(resolve => setImmediate(resolve));
  return {elements, storage, requests, run:code => vm.runInContext(code, context)};
}

test('snapshot and live events deduplicate text and close completed subscriptions', async () => {
  const snapshot = {messages:[], runs:[{run_id:'run-1', kind:'foreground',status:'running',cursor:2,pending_approvals:[],
    events:[{seq:1,data:{kind:'text.delta',text:'hel'}},{seq:2,data:{kind:'text.delta',text:'lo'}}]}]};
  const app = await page(snapshot);
  assert.equal(app.run("runs.get('run-1').text.textContent"), 'hello');
  app.run("runs.get('run-1').stream.onmessage({lastEventId:'3',data:JSON.stringify({kind:'text.delta',text:' world'})})");
  await app.run('refresh()');
  assert.equal(app.run("runs.get('run-1').text.textContent"), 'hello world');
  app.run("globalThis.previousStream = runs.get('run-1').stream; apply(runs.get('run-1'), 4, {kind:'answer',text:'complete answer'}); apply(runs.get('run-1'), 5, {kind:'run.finished',status:'completed'})");
  assert.equal(app.run("runs.get('run-1').text.textContent"), 'complete answer');
  assert.equal(app.run('previousStream.closed'), true);
});

test('approvals restored from a snapshot target the exact operation', async () => {
  const snapshot = {messages:[],runs:[{run_id:'team-1',kind:'team',status:'running',cursor:0,events:[],
    pending_approvals:[{approval_id:'approval-1',tool:'edit_file',arguments:{path:'a.py'}}]}]};
  const app = await page(snapshot);
  await app.run("runs.get('team-1').approvals.children[0].children[1].click()");
  assert.equal(app.requests.at(-1).path, '/runs/team-1/approvals/approval-1');
  assert.deepEqual(app.requests.at(-1).body, {approved:true});
  assert.equal(app.run("runs.get('team-1').pending.size"), 0);
});

test('unconfirmed submissions retain their request ID across retries', async () => {
  let attempts = 0;
  const app = await page({messages:[],runs:[]}, async () => {
    if (++attempts === 1) throw new Error('response lost');
    return {run_id:'run-1',status:'queued'};
  });
  app.run("byId('message').value = 'hello'");
  await app.elements.get('form').onsubmit({preventDefault(){}});
  assert.equal(app.storage.has('trailcode.pending'), true);
  const pending = JSON.parse(app.storage.get('trailcode.pending'));
  await app.elements.get('retry').click();
  const submissions = app.requests.filter(item => item.path.endsWith('/messages'));
  assert.equal(submissions.length, 2);
  assert.equal(submissions[0].body.request_id, pending.request_id);
  assert.equal(submissions[1].body.request_id, pending.request_id);
  assert.equal(app.storage.has('trailcode.pending'), false);
});
