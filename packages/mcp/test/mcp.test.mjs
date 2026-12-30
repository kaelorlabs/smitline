import assert from 'node:assert/strict';
import { PassThrough } from 'node:stream';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { ColleagueError, RuntimeError } from '../../sdk-typescript/src/index.mjs';
import { CALLS_INSTRUCTIONS, createMcpSession, TOOL_DEFINITIONS } from '../src/session.mjs';
import { startStdioServer } from '../src/server.mjs';

const serverPath = fileURLToPath(new URL('../src/server.mjs', import.meta.url));

function createFakeColleague() {
  return {
    async startCall(brief) { return { id: 'call-0123456789abcdef', status: 'queued', brief }; },
    async listVoices() { return { default: 'marin', voices: ['marin'] }; },
  };
}

async function call(session, method, params, id = 1) {
  return session.dispatch({ jsonrpc: '2.0', id, method, params });
}

test('initialize describes calls and meetings, and lists only the call tools', async () => {
  const session = createMcpSession({ colleague: createFakeColleague(), log() {} });
  const init = await call(session, 'initialize', {
    protocolVersion: '2025-06-18',
    clientInfo: { name: 'test', version: '1' },
    capabilities: {},
  });
  assert.equal(init.result.serverInfo.name, 'smitline');
  assert.equal(init.result.capabilities.extensions, undefined);
  assert.match(init.result.instructions, /start_call/);
  assert.match(init.result.instructions, /channel 'meeting'/);
  const listed = await call(session, 'tools/list', {});
  const names = listed.result.tools.map((tool) => tool.name);
  assert.deepEqual(names, [
    'start_call', 'check_call_brief', 'wait_for_call', 'get_call', 'get_call_update', 'list_calls',
    'save_call_note', 'list_contacts',
    'send_call_instruction', 'reply_to_call_request', 'end_call', 'transfer_call_to_me', 'list_voices',
    'get_profile', 'update_profile', 'how_to_smitline',
  ]);
  assert.equal(listed.result.tools.length, TOOL_DEFINITIONS.length);
  const startTool = listed.result.tools.find((tool) => tool.name === 'start_call');
  assert.deepEqual(startTool.inputSchema.properties.channel.enum, ['phone', 'meeting']);
  assert.equal(startTool.inputSchema.properties.agentSession, undefined);
});

test('removed meeting and coding tools are unknown', async () => {
  const session = createMcpSession({ colleague: createFakeColleague(), log() {} });
  for (const name of ['join_current_meeting', 'start_meeting', 'get_meeting_handoff', 'pair_runner']) {
    const result = await call(session, 'tools/call', { name, arguments: {} });
    assert.equal(result.result.isError, true);
    assert.match(result.result.structuredContent.message, /unknown tool/);
  }
  const tasks = await call(session, 'tasks/get', { taskId: 'task-1' });
  assert.equal(tasks.error.code, -32601);
});

test('a meeting is joined through start_call', async () => {
  const session = createMcpSession({ colleague: createFakeColleague(), log() {} });
  const brief = { channel: 'meeting', to: 'https://zoom.us/j/555', objective: 'Take notes on the roadmap review' };
  const started = await call(session, 'tools/call', { name: 'start_call', arguments: brief });
  assert.deepEqual(started.result.structuredContent.brief, brief);
});

test('notes for later calls, contacts, and list filters reach the SDK', async () => {
  const seen = [];
  const colleague = {
    async listCalls(limit, filters) { seen.push(['listCalls', limit, filters]); return []; },
    async saveCallNote(callId, text) { seen.push(['saveCallNote', callId, text]); return { id: callId }; },
    async listContacts() { seen.push(['listContacts']); return [{ number: '+14155550142' }]; },
  };
  const session = createMcpSession({ colleague, log() {} });
  await call(session, 'tools/call', { name: 'list_calls', arguments: { task: 'roof-quotes', channel: 'phone' } });
  await call(session, 'tools/call', { name: 'save_call_note', arguments: { callId: 'call-0123456789abcdef', text: 'Apex: $14,200.' } });
  const contacts = await call(session, 'tools/call', { name: 'list_contacts', arguments: {} });
  assert.deepEqual(contacts.result.structuredContent, { contacts: [{ number: '+14155550142' }] });
  assert.deepEqual(seen, [
    ['listCalls', 20, { channel: 'phone', task: 'roof-quotes' }],
    ['saveCallNote', 'call-0123456789abcdef', 'Apex: $14,200.'],
    ['listContacts'],
  ]);
  const empty = await call(session, 'tools/call', { name: 'save_call_note', arguments: { callId: 'call-0123456789abcdef', text: ' ' } });
  assert.equal(empty.result.isError, true);
  const start = TOOL_DEFINITIONS.find((tool) => tool.name === 'start_call');
  assert.deepEqual(Object.keys(start.inputSchema.properties.carryFrom.properties), ['task', 'contact', 'calls']);
});

test('a meeting brief can carry its dial-in, and start_call passes it on', async () => {
  const start = TOOL_DEFINITIONS.find((tool) => tool.name === 'start_call');
  const dialIn = start.inputSchema.properties.dialIn;
  assert.equal(dialIn.additionalProperties, false);
  assert.deepEqual(Object.keys(dialIn.properties).sort(), ['invite', 'keys', 'meetingId', 'number', 'passcode', 'platform']);
  assert.match(start.inputSchema.properties.to.description, /dial-in number/);
  // A dial-in number that is not Zoom's own keeps a phone call's hours, which afterHours lifts.
  assert.match(dialIn.description, /Zoom's own dial-in numbers can be dialed any time/);
  assert.match(start.inputSchema.properties.afterHours.description, /meetings with dialIn/);
  const briefs = [];
  const session = createMcpSession({ colleague: { async startCall(brief) { briefs.push(brief); return { id: 'call-0123456789abcdef', status: 'queued' }; } }, log() {} });
  const brief = { channel: 'meeting', objective: 'Take notes', dialIn: { invite: 'Meeting ID: 859 5128 9482\n+14388097799,,85951289482#' } };
  await call(session, 'tools/call', { name: 'start_call', arguments: brief });
  assert.deepEqual(briefs, [brief]);
});

test('agents are told to pass the dial-in up front for Google Meet, and check_call_brief warns without it', async () => {
  const start = TOOL_DEFINITIONS.find((tool) => tool.name === 'start_call');
  // Google often turns guest bots away: with dialIn, Smitline joins by phone by itself.
  assert.match(start.inputSchema.properties.dialIn.description, /For Google Meet, pass it whenever the invitation has a Join by phone number/);
  assert.match(start.inputSchema.properties.to.description, /Google Meet link, add dialIn too/);
  const check = TOOL_DEFINITIONS.find((tool) => tool.name === 'check_call_brief');
  assert.match(check.description, /warnings that would not stop it/);
  const warning = 'Google Meet often turns guest bots away: pass dialIn.';
  const session = createMcpSession({
    colleague: { async checkCall(brief) { return { ok: true, brief, problems: [], warnings: [warning], carried: 0 }; } },
    log() {},
  });
  const checked = await call(session, 'tools/call', {
    name: 'check_call_brief', arguments: { channel: 'meeting', to: 'https://meet.google.com/abc-defg-hij', objective: 'Take notes' },
  });
  assert.equal(checked.result.isError, false);
  assert.deepEqual(checked.result.structuredContent.warnings, [warning]);
  assert.equal(checked.result.structuredContent.ok, true);
});

test('a result that says why and what next reaches the agent as is', async () => {
  const result = {
    outcome: 'not_reached', summary: 'Google Meet did not let Smitline in as a guest.',
    reason: 'Google Meet did not let Smitline in as a guest.',
    hint: 'Ask the user for the Join by phone number and PIN from the invitation, if it has them, then start again with them as dialIn.',
    details: [], decisions: [], actionItems: [], openQuestions: [], transcript: [], durationSeconds: 0,
  };
  const session = createMcpSession({
    colleague: { async getCall(callId) { return { id: callId, channel: 'meeting', status: 'completed', result }; } },
    log() {},
  });
  const got = await call(session, 'tools/call', { name: 'get_call', arguments: { callId: 'call-0123456789abcdef' } });
  assert.equal(got.result.structuredContent.result.reason, result.reason);
  assert.equal(got.result.structuredContent.result.hint, result.hint);
});

test('the card follows a call with get_call_update: a read, cut to the card, and "unchanged" when nothing moved', async () => {
  const callId = 'call-0123456789abcdef';
  const asked = [];
  let record = {
    id: callId, version: 7, channel: 'phone', status: 'in_progress', owner: 'local',
    brief: { channel: 'phone', to: '+15550100', objective: 'Book a table', contact: { name: 'Bawarchi', notes: 'x' }, context: 'long' },
    answeredAt: '2026-11-02T17:00:00Z', line: { providerCallSid: 'CA1' }, usage: { voiceSeconds: 4 },
    transcript: ['one', 'two', 'three', 'four'].map((text, index) => ({ speaker: index % 2 ? 'other' : 'agent', text, at: 'x' })),
    requests: [{ id: 'r1', kind: 'question', state: 'open', text: 'Parking?', askedBy: 'Sam', openedAt: 'x', context: ['a'],
      thread: [{ from: 'call', type: 'ask', text: 'Parking?', at: 'x' }] }],
    charge: { status: 'pending', held: '$1.00' }, callUrl: 'https://app.example.com/app/calls/x',
  };
  const colleague = {
    async getCall(id) { asked.push(['getCall', id]); return record; },
    async waitForCall(...args) { asked.push(['waitForCall', ...args]); return record; },
  };
  const session = createMcpSession({ colleague, log() {} });
  const update = async (args) => (await call(session, 'tools/call', { name: 'get_call_update', arguments: args })).result;

  let got = await update({ callId });
  assert.equal(got.isError, false);
  assert.deepEqual(got._meta, { callId });
  assert.equal(got.content[0].text.split('\n')[0], callId);
  assert.deepEqual(JSON.parse(got.content[0].text.split('\n').slice(1).join('\n')), got.structuredContent);
  const card = got.structuredContent;
  assert.deepEqual([card.callId, card.id, card.status, card.version, card.nextPollMs], [callId, callId, 'in_progress', 7, 5000]);
  assert.deepEqual(card.brief, { channel: 'phone', to: '+15550100', contact: { name: 'Bawarchi' } });
  assert.deepEqual(card.transcript.map((line) => line.text), ['two', 'three', 'four']);
  assert.deepEqual(card.transcript[0], { speaker: 'other', text: 'two' });
  assert.equal(card.transcriptCount, 4);
  assert.equal(card.requestCount, 1);
  assert.deepEqual(card.requests, [{ id: 'r1', kind: 'question', state: 'open', text: 'Parking?', askedBy: 'Sam',
    thread: [{ from: 'call', type: 'ask', text: 'Parking?' }] }]);
  assert.deepEqual(card.charge, record.charge);
  assert.equal(card.callUrl, record.callUrl);
  for (const field of ['owner', 'line', 'usage', 'next', 'live']) assert.equal(field in card, false, field);

  got = await update({ callId, ifVersion: 7 });
  assert.deepEqual(got.structuredContent, { id: callId, callId, status: 'in_progress', version: 7, unchanged: true, nextPollMs: 5000 });
  assert.deepEqual(got._meta, { callId });
  assert.equal((await update({ callId, ifVersion: 6 })).structuredContent.unchanged, undefined);

  // The pace follows the status, and an ended call gets its whole transcript and no requests.
  for (const [status, ms] of [['queued', 3000], ['connecting', 3000], ['ringing', 3000], ['waiting', 3000],
    ['summarizing', 3000], ['completed', 0], ['failed', 0], ['canceled', 0]]) {
    record = { ...record, status };
    assert.equal((await update({ callId, ifVersion: 7 })).structuredContent.nextPollMs, ms, status);
  }
  record = { id: callId, version: 9, status: 'completed', brief: { to: '+15550100' }, requests: record.requests,
    result: { outcome: 'achieved', summary: 'Booked.', transcript: [{ speaker: 'agent', text: 'a' }, { speaker: 'other', text: 'b' },
      { speaker: 'agent', text: 'c' }, { speaker: 'other', text: 'd' }] } };
  const done = (await update({ callId, ifVersion: 7 })).structuredContent;
  assert.deepEqual(done.transcript.map((line) => line.text), ['a', 'b', 'c', 'd']);
  assert.equal(done.result.transcript, undefined);
  assert.equal(done.result.summary, 'Booked.');
  assert.equal(done.requests, undefined);
  assert.equal(done.requestCount, 1);
  // A record without a version is never "unchanged".
  record = { id: callId, status: 'ringing' };
  assert.equal((await update({ callId, ifVersion: 0 })).structuredContent.unchanged, undefined);

  // The card's reads never wait, so they never count as the agent following the call.
  assert.ok(asked.length > 0 && asked.every(([method]) => method === 'getCall'));
  for (const args of [{ callId: '../etc' }, { callId, ifVersion: -1 }, { callId, ifVersion: 1.5 }, { callId, ifVersion: '7' }]) {
    const refused = await update(args);
    assert.equal(refused.isError, true, JSON.stringify(args));
    assert.equal(refused.structuredContent.code, 'validation');
  }
  const tool = TOOL_DEFINITIONS.find((item) => item.name === 'get_call_update');
  assert.deepEqual(tool._meta.ui, { visibility: ['app'] });
  assert.equal(tool._meta['openai/widgetAccessible'], true);
  assert.equal(tool._meta['openai/outputTemplate'], undefined);
  assert.equal(tool.annotations.readOnlyHint, true);
  assert.match(tool.description, /not for agents/);
});

test('startup errors are mapped without leaking tokens', async () => {
  const colleague = {
    async startCall() {
      throw new ColleagueError('Bearer secret-token-value rejected', { code: 'startup', status: 503 });
    },
  };
  const session = createMcpSession({ colleague, log() {} });
  const result = await call(session, 'tools/call', {
    name: 'start_call', arguments: { channel: 'phone', to: '+14155550142', objective: 'x' },
  });
  assert.equal(result.result.isError, true);
  assert.equal(result.result.structuredContent.code, 'startup');
  assert.ok(!JSON.stringify(result).includes('secret-token-value'));
});

test('stdio stdout is protocol frames only', async () => {
  const stdin = new PassThrough();
  const stdout = new PassThrough();
  let out = '';
  stdout.on('data', (chunk) => { out += chunk; });
  const { session } = startStdioServer({
    stdin,
    stdout,
    colleague: createFakeColleague(),
    installSignals: false,
    log() {},
  });
  stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2025-06-18' } })}\n`);
  stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} })}\n`);
  await new Promise((resolve) => setTimeout(resolve, 40));
  await session.shutdown();
  assert.ok(!out.includes('secret'));
  assert.ok(!out.includes('Bearer'));
  for (const line of out.split('\n').filter(Boolean)) {
    const parsed = JSON.parse(line);
    assert.equal(parsed.jsonrpc, '2.0');
  }
});

test('spawned process does not print logs on stdout', async () => {
  const child = spawn(process.execPath, [serverPath], { stdio: ['pipe', 'pipe', 'pipe'] });
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (chunk) => { stdout += chunk; });
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {} })}\n`);
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline && !(stdout.includes('"jsonrpc"'))) {
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  child.kill('SIGTERM');
  await new Promise((resolve) => child.on('close', resolve));
  assert.ok(stdout.includes('"jsonrpc":"2.0"') || stdout.includes('"jsonrpc": "2.0"'));
  for (const line of stdout.split('\n').filter(Boolean)) {
    const parsed = JSON.parse(line);
    assert.equal(parsed.jsonrpc, '2.0');
  }
  assert.ok(!stdout.toLowerCase().includes('daemon.auth'));
  assert.ok(!stdout.includes('Bearer'));
});

test('call tools map to the SDK and surface brief questions', async () => {
  const calls = [];
  const callId = 'call-0123456789abcdef';
  const colleague = {
    async startCall(brief) { calls.push(['start', brief]); return { id: callId, status: 'queued' }; },
    async checkCall(brief) { calls.push(['check', brief]); return { ok: true, problems: [] }; },
    async waitForCall(id, timeout, options) {
      calls.push(['wait', id, timeout, options]);
      return { id, status: 'completed', result: { outcome: 'achieved' } };
    },
    async getCall(id) { return { id, status: 'ringing' }; },
    async listCalls(limit) { calls.push(['list', limit]); return []; },
    async instructCall(id, text, options) { calls.push(['instruct', id, text, options]); return { delivered: true }; },
    async replyToRequest(id, requestId, reply) { calls.push(['reply', id, requestId, reply]); return { delivered: true }; },
    async endCall(id) { return { id, status: 'summarizing' }; },
    async transferCall() { return { transferred: true }; },
    async listVoices() { return { default: 'marin', voices: ['marin'] }; },
    async getProfile() { calls.push(['profile']); return { version: 1 }; },
    async updateProfile(update) { calls.push(['update-profile', update]); return { version: 1, ...update }; },
  };
  const session = createMcpSession({ colleague, log() {} });
  const brief = { channel: 'phone', to: '+14155550142', onBehalfOf: 'Robin', objective: 'Book a table' };
  const started = await call(session, 'tools/call', { name: 'start_call', arguments: brief });
  assert.equal(JSON.parse(started.result.content[0].text).id, callId);
  const waited = await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId } });
  assert.equal(JSON.parse(waited.result.content[0].text).result.outcome, 'achieved');
  // An agent's wait always follows live, from the start when it passes no cursor, so it counts
  // as following the call and a request wakes it.
  assert.deepEqual(calls[1], ['wait', callId, 50, { since: '', others: true }]);
  await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, since: '', timeoutSeconds: 20 } });
  // Following live also watches the agent's other calls, unless it opts out.
  assert.deepEqual(calls.at(-1), ['wait', callId, 20, { since: '', others: true }]);
  await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, since: '14' } });
  assert.deepEqual(calls.at(-1), ['wait', callId, 50, { since: '14', others: true }]);
  await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, since: '14', others: false } });
  assert.deepEqual(calls.at(-1), ['wait', callId, 50, { since: '14', others: false }]);
  const badOthers = await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, since: '', others: 'yes' } });
  assert.equal(badOthers.result.isError, true);
  const badSince = await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, since: 'x' } });
  assert.equal(badSince.result.isError, true);
  await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, only: 'requests' } });
  assert.deepEqual(calls.at(-1), ['wait', callId, 50, { since: '', only: 'requests', others: true }]);
  const badOnly = await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId, only: 'all' } });
  assert.equal(badOnly.result.isError, true);
  await call(session, 'tools/call', {
    name: 'reply_to_call_request',
    arguments: { callId, requestId: 'r2', type: 'status', text: 'Nov 3 or Nov 10?', announce: true },
  });
  assert.deepEqual(calls.at(-1), ['reply', callId, 'r2', { type: 'status', text: 'Nov 3 or Nov 10?', announce: true }]);
  await call(session, 'tools/call', {
    name: 'reply_to_call_request',
    arguments: { callId, requestId: 'r2', type: 'done', text: 'Added it.', ok: true, details: 'https://x/pr/81' },
  });
  assert.deepEqual(calls.at(-1), ['reply', callId, 'r2', { type: 'done', text: 'Added it.', ok: true, details: 'https://x/pr/81' }]);
  for (const bad of [{ requestId: 'x', type: 'done', text: 'a' }, { requestId: 'r1', type: 'maybe', text: 'a' },
    { requestId: 'r1', type: 'done', text: ' ' }]) {
    const refused = await call(session, 'tools/call', { name: 'reply_to_call_request', arguments: { callId, ...bad } });
    assert.equal(refused.result.isError, true, JSON.stringify(bad));
  }
  calls.splice(2);
  await call(session, 'tools/call', {
    name: 'send_call_instruction', arguments: { callId, text: 'Ask about parking' },
  });
  assert.deepEqual(calls[2], ['instruct', callId, 'Ask about parking', { silent: false }]);
  await call(session, 'tools/call', {
    name: 'send_call_instruction', arguments: { callId, text: 'He tried it yesterday', silent: true },
  });
  assert.deepEqual(calls[3], ['instruct', callId, 'He tried it yesterday', { silent: true }]);
  await call(session, 'tools/call', { name: 'get_profile', arguments: {} });
  const people = [{ name: 'Sam', relationship: 'close friend', phone: '+14155550143' }];
  await call(session, 'tools/call', { name: 'update_profile', arguments: { people } });
  assert.deepEqual(calls.slice(4), [['profile'], ['update-profile', { people }]]);
  const listed = await call(session, 'tools/list', {});
  const startTool = listed.result.tools.find((tool) => tool.name === 'start_call');
  assert.ok(startTool.inputSchema.properties.questions);
  assert.equal(startTool.inputSchema.properties.context.anyOf[1].properties.details.maxLength, 24000);
  calls.length = 0;
  const bad = await call(session, 'tools/call', { name: 'get_call', arguments: { callId: '../etc' } });
  assert.deepEqual(calls, []);
  assert.equal(bad.result.isError, true);

  colleague.startCall = async () => {
    const error = new ColleagueError('brief is missing objective', { code: 'brief_incomplete', status: 422 });
    error.details = { missing: [{ field: 'objective', question: 'What should the call achieve?' }] };
    throw error;
  };
  const incomplete = await call(session, 'tools/call', {
    name: 'start_call', arguments: { channel: 'phone', to: '+14155550142' },
  });
  assert.equal(incomplete.result.isError, true);
  const payload = JSON.parse(incomplete.result.content[0].text);
  assert.equal(payload.details.missing[0].question, 'What should the call achieve?');
});

test('start_call and wait_for_call results start with what to do next', async () => {
  const callId = 'call-0123456789abcdef';
  const otherId = 'call-fedcba9876543210';
  const answers = [];
  const colleague = {
    async startCall(brief) { return { id: callId, status: 'queued', brief }; },
    async waitForCall() {
      const answer = answers.shift();
      if (answer instanceof Error) throw answer;
      return answer;
    },
    async getCall(id) { return { id, status: 'in_progress' }; },
  };
  const session = createMcpSession({ colleague, log() {} });
  const tool = async (name, args) => {
    const reply = await call(session, 'tools/call', { name, arguments: args });
    const parsed = JSON.parse(reply.result.content[0].text);
    assert.deepEqual(parsed, reply.result.structuredContent);
    return parsed;
  };
  const wait = async (record) => {
    answers.push(record);
    const result = await tool('wait_for_call', { callId });
    assert.equal(Object.keys(result)[0], 'next');
    return result;
  };

  const started = await tool('start_call', { channel: 'phone', to: '+14155550142', objective: 'Book a table' });
  assert.equal(Object.keys(started)[0], 'next');
  assert.match(started.next, new RegExp(`wait_for_call with callId "${callId}" and since ""`));
  assert.match(started.next, /same turn/);
  assert.match(started.next, /until status is completed, failed, or canceled/);
  assert.equal(started.status, 'queued');

  const live = (extra = {}) => ({ id: callId, status: 'in_progress', live: { cursor: '41', transcript: [], requests: [], otherRequests: [], ...extra } });
  let result = await wait(live());
  assert.match(result.next, new RegExp(`call wait_for_call again with callId "${callId}" and since "41"`));
  assert.doesNotMatch(result.next, /reply_to_call_request/);
  assert.equal(result.live.cursor, '41');

  // A request comes first, answered with a reply and not repeated as an instruction.
  const asked = { type: 'ask', id: 'r1', kind: 'question', text: 'Who is listening?' };
  result = await wait({ ...live({ requests: [asked] }), requests: [{ id: 'r1', state: 'open' }] });
  assert.match(result.next, /^Answer each item in live\.requests with reply_to_call_request first/);
  assert.match(result.next, /don't also send it with send_call_instruction/);
  assert.match(result.next, /since "41"/);
  // Read again from the start, an answered request is not asked about again; their answer to
  // your question (add) on a request still being worked on is.
  result = await wait({ ...live({ requests: [asked] }), requests: [{ id: 'r1', state: 'done' }] });
  assert.doesNotMatch(result.next, /reply_to_call_request/);
  result = await wait({ ...live({ requests: [asked, { type: 'add', id: 'r1', text: 'Nov 3' }] }), requests: [{ id: 'r1', state: 'working' }] });
  assert.match(result.next, /^Answer each item in live\.requests/);
  // A message for the user is noted, not asked of the agent: nothing to answer.
  const message = { type: 'ask', id: 'r4', kind: 'message', text: 'Tell them thanks for dinner' };
  result = await wait({ ...live({ requests: [message] }), requests: [{ id: 'r4', state: 'noted' }] });
  assert.doesNotMatch(result.next, /reply_to_call_request/);
  result = await wait(live({ requests: [message] })); // even read before the record lists it
  assert.doesNotMatch(result.next, /reply_to_call_request/);
  result = await wait(live({ otherRequests: [{ callId: otherId, id: 'r2', text: 'Call Smith' }] }));
  assert.match(result.next, /live\.otherRequests \(on its own callId\)/);

  // On hold nothing is said for a long time: wait longer, and hear at once when someone picks up.
  result = await wait({ ...live(), brief: { maxHoldMinutes: 90 }, hold: { onHold: true, seconds: 300, times: 1 } });
  assert.match(result.next, /^The call is on hold: Smitline waits by itself/);
  assert.match(result.next, /timeoutSeconds 280/);
  assert.match(result.next, /90 minutes on hold/);
  assert.match(result.next, /since "41"/);
  result = await wait({ ...live(), hold: { onHold: false, seconds: 300, times: 1 } });
  assert.match(result.next, /^The call is in progress/);
  // A request still comes first while on hold.
  result = await wait({ ...live({ requests: [asked] }), requests: [{ id: 'r1', state: 'open' }], hold: { onHold: true } });
  assert.match(result.next, /^Answer each item in live\.requests/);

  result = await wait({ ...live(), status: 'summarizing' });
  assert.match(result.next, /result is being written/);
  result = await wait({ id: callId, status: 'completed', live: { cursor: '60' }, result: { outcome: 'achieved', openRequests: [] } });
  assert.match(result.next, /^The call has ended: tell the user the outcome/);
  assert.doesNotMatch(result.next, /openRequests/);
  result = await wait({ id: callId, status: 'completed', result: { outcome: 'partial', openRequests: [{ id: 'r3' }] } });
  assert.match(result.next, /finish result\.openRequests/);
  assert.doesNotMatch(result.next, /result\.messages/);
  result = await wait({ id: callId, status: 'completed', result: { outcome: 'achieved', messages: [{ id: 'r4', text: 'Thanks' }] } });
  assert.match(result.next, /^The call has ended: tell the user the outcome/);
  assert.match(result.next, /Pass on result\.messages too/);
  result = await wait({ id: callId, status: 'failed', error: 'The call could not be placed.' });
  assert.match(result.next, /^The call failed: tell the user what went wrong/);
  assert.match(result.next, /how_to_smitline \(topic troubleshooting\)/);
  // A hint the daemon sent is replaced, still first.
  result = await wait({ next: 'stale', ...live() });
  assert.notEqual(result.next, 'stale');

  // Other tools, and failures, carry no next.
  assert.equal((await tool('get_call', { callId })).next, undefined);
  answers.push(Object.assign(new Error('call not found'), { code: 'not_found' }));
  const failed = await call(session, 'tools/call', { name: 'wait_for_call', arguments: { callId } });
  assert.equal(failed.result.isError, true);
  assert.equal(failed.result.structuredContent.next, undefined);
});

test('a start_call sent again says so first, then what to do, as for a call just started', async () => {
  const callId = 'call-0123456789abcdef';
  const notice = 'This call was already started by the same request, so the number was not dialed again: this is that call.';
  const brief = { channel: 'phone', to: '+14155550142', objective: 'Book a table' };
  const record = { id: callId, status: 'queued', brief };
  const answers = [record, { ...record, status: 'in_progress', alreadyStarted: true, notice }];
  const session = createMcpSession({ colleague: { async startCall() { return answers.shift(); } }, log() {} });
  const start = async () => (await call(session, 'tools/call', { name: 'start_call', arguments: brief })).result;

  const first = await start();
  const again = await start();
  assert.equal(again.isError, false);
  assert.deepEqual(JSON.parse(again.content[0].text), again.structuredContent);
  assert.equal(Object.keys(again.structuredContent)[0], 'next');
  assert.equal(again.structuredContent.next, `${notice} ${first.structuredContent.next}`);
  assert.match(again.structuredContent.next, new RegExp(`wait_for_call with callId "${callId}" and since ""`));
  // The same shape, plus the field that says it; the sentence is said once.
  const { next: _step, alreadyStarted, ...rest } = again.structuredContent;
  assert.equal(alreadyStarted, true);
  assert.deepEqual(rest, { ...record, status: 'in_progress' });
  assert.equal(first.structuredContent.alreadyStarted, undefined);
});

test('a refusal carries the daemon\'s own code, what to do and the call in the way', async () => {
  const refusal = (code, details) => Object.assign(
    new RuntimeError(`Refused: ${code}.`, { code, status: 409 }), details ? { details } : {});
  const errors = [
    refusal('call_in_progress', { callId: 'call-0123456789abcdef', callStatus: 'in_progress' }),
    new RuntimeError('The daemon request failed'),
    Object.assign(new Error('call not found'), { code: 'not_found' }),
  ];
  const session = createMcpSession({ colleague: { async startCall() { throw errors.shift(); } }, log() {} });
  const refused = async () => {
    const reply = await call(session, 'tools/call', { name: 'start_call', arguments: { channel: 'phone', to: '+14155550142', objective: 'x' } });
    assert.equal(reply.result.isError, true);
    return JSON.parse(reply.result.content[0].text);
  };
  assert.deepEqual(await refused(), {
    code: 'runtime', reason: 'call_in_progress', message: 'Refused: call_in_progress.',
    details: { callId: 'call-0123456789abcdef', callStatus: 'in_progress' },
  });
  // Nothing more to say when the code is the group's own, or already the daemon's.
  assert.deepEqual(await refused(), { code: 'runtime', message: 'The daemon request failed' });
  assert.deepEqual(await refused(), { code: 'not_found', message: 'call not found' });
});

test('the tools tell agents to follow a call in the same turn, with canDo, answering with replies', () => {
  const tools = Object.fromEntries(TOOL_DEFINITIONS.map((tool) => [tool.name, tool]));
  const text = [CALLS_INSTRUCTIONS, JSON.stringify(TOOL_DEFINITIONS)].join('\n');
  // Without canDo nothing reaches the agent (call_service.note_request): no text may say otherwise.
  assert.doesNotMatch(text, /outside canDo/);
  for (const said of [CALLS_INSTRUCTIONS, tools.start_call.description, tools.wait_for_call.description]) {
    assert.match(said, /same turn/);
    assert.match(said, /completed, failed, or canceled/);
  }
  for (const said of [CALLS_INSTRUCTIONS, tools.start_call.description]) {
    assert.match(said, /canDo whenever you could help the people on the call, at least by answering questions about the user's work/);
    // Clicks: the read tools and the two used during a call are suggested for always allow, never start_call.
    assert.match(said, /wait_for_call, get_call and list_calls, and the two tools you use during a call \(send_call_instruction, reply_to_call_request\), to "Always allow"/);
    assert.match(said, /never suggest it for start_call/);
  }
  const canDo = tools.start_call.inputSchema.properties.canDo.description;
  assert.match(canDo, /Set it whenever you could help them/);
  assert.match(canDo, /Without it nothing they ask reaches you/);
  assert.match(tools.reply_to_call_request.description, /don't repeat it with send_call_instruction/);
  assert.match(tools.send_call_instruction.description, /Not for answering a request from the call/);
  assert.match(CALLS_INSTRUCTIONS, /don't repeat it with send_call_instruction/);
  assert.match(tools.wait_for_call.inputSchema.properties.since.description, /the default/);
});

test('each tool says honestly what it does: only lookups are read-only', () => {
  // Clients decide from these hints whether to ask the user, and directory reviews check that each
  // one fits. The in-call tools used to say read-only so they ran without asking; Claude Code also
  // repeats a read-only call after a dropped connection, so an instruction could be spoken twice.
  const hints = Object.fromEntries(TOOL_DEFINITIONS.map((tool) => [tool.name, tool.annotations]));
  const readOnly = Object.keys(hints).filter((name) => hints[name].readOnlyHint).sort();
  assert.deepEqual(readOnly, ['check_call_brief', 'get_call', 'get_call_update', 'get_profile', 'how_to_smitline', 'list_calls',
    'list_contacts', 'list_voices', 'wait_for_call']);
  // Ending, handing over and replacing are destructive; the other write tools only add.
  const destructive = Object.keys(hints).filter((name) => hints[name].destructiveHint).sort();
  assert.deepEqual(destructive, ['end_call', 'save_call_note', 'transfer_call_to_me']);
  for (const [name, hint] of Object.entries(hints)) {
    assert.equal(typeof hint.readOnlyHint, 'boolean', name);
    assert.equal(typeof hint.openWorldHint, 'boolean', name);
    if (!hint.readOnlyHint) {
      assert.equal(typeof hint.destructiveHint, 'boolean', name);
      assert.equal(typeof hint.idempotentHint, 'boolean', name);
    }
  }
  // Saying something twice, or a second goodbye, is not safe to repeat; a note saved twice is the same note.
  assert.equal(hints.send_call_instruction.idempotentHint, false);
  assert.equal(hints.reply_to_call_request.idempotentHint, false);
  assert.equal(hints.end_call.idempotentHint, false);
  assert.equal(hints.save_call_note.idempotentHint, true);
});

test('every tool has a title, in its annotations too', () => {
  // Claude's directory checks title among each tool's annotations (annotations.title); MCP's newer
  // top-level title is what most apps show. The two must say the same.
  for (const tool of TOOL_DEFINITIONS) {
    assert.equal(typeof tool.title, 'string', tool.name);
    assert.ok(tool.title.trim(), tool.name);
    assert.equal(tool.annotations.title, tool.title, tool.name);
  }
});
