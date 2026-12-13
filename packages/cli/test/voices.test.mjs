import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { GPT_LIVE_MODELS, GPT_LIVE_VOICES, liveModel, readEnv, validateSetting } from '../src/setup.mjs';

const cli = fileURLToPath(new URL('../src/smitline.mjs', import.meta.url));

function runCli(args) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [cli, ...args], { stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });
    child.on('close', (code) => resolve({ code, stdout, stderr }));
  });
}

test('the meeting voice is a setting of its own, checked like the phone calls\' one', () => {
  assert.equal(validateSetting('SMITLINE_MEETING_VOICE', 'cinder'), 'cinder');
  assert.throws(() => validateSetting('SMITLINE_MEETING_VOICE', 'alloy'), /SMITLINE_MEETING_VOICE must be one of: marin/);
  const env = { SMITLINE_EXTRA_VOICES: 'aurora' };
  assert.equal(validateSetting('SMITLINE_MEETING_VOICE', 'aurora', { env }), 'aurora');
});

test('the CLI offers the same voices as the runtime, OpenAI\'s language voices among them', async () => {
  const runtime = await fs.readFile(new URL('../../../meeting-runtime/voice_core.py', import.meta.url), 'utf8');
  const listed = runtime.match(/^GPT_LIVE_VOICES = \(([^)]*)\)/m)[1].match(/'[a-z]+'/g).map((name) => name.slice(1, -1));
  assert.deepEqual(GPT_LIVE_VOICES, listed);
  for (const voice of ['nuri', 'juni', 'flitz', 'brise', 'sillage', 'nira', 'harema', 'shida', 'noeul']) {
    assert.equal(validateSetting('SMITLINE_VOICE', voice), voice);
  }
});

test('the voice model is gpt-live-1.1 unless SMITLINE_VOICE_MODEL names another GPT-Live model, as in the runtime', async () => {
  const runtime = await fs.readFile(new URL('../../../meeting-runtime/voice_core.py', import.meta.url), 'utf8');
  const models = runtime.match(/^LIVE_MODELS = \(([^)]*)\)/m)[1].match(/'[^']+'/g).map((name) => name.slice(1, -1));
  assert.deepEqual(GPT_LIVE_MODELS, models);
  assert.equal(runtime.match(/^LIVE_MODEL = '([^']+)'/m)[1], GPT_LIVE_MODELS[0]);
  assert.equal(liveModel({}), 'gpt-live-1.1');
  assert.equal(liveModel({ SMITLINE_VOICE_MODEL: ' gpt-live-1 ' }), 'gpt-live-1');
  assert.equal(liveModel({ SMITLINE_VOICE_MODEL: 'gpt-realtime-2.1' }), 'gpt-live-1.1');
  assert.equal(validateSetting('SMITLINE_VOICE_MODEL', 'gpt-live-1'), 'gpt-live-1');
  assert.throws(() => validateSetting('SMITLINE_VOICE_MODEL', 'gpt-live-2'), /must be one of: gpt-live-1\.1, gpt-live-1/);
});

test('setup voice --meeting sets the meeting voice, and --meeting default goes back to the phone one', async (t) => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'smitline-voices-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  await fs.writeFile(path.join(root, '.env'), 'SMITLINE_VOICE=quartz\n');
  let run = await runCli(['setup', 'voice', '--meeting', 'cinder', '--root', root]);
  assert.equal(run.code, 0, run.stderr);
  let shown = JSON.parse(run.stdout);
  assert.deepEqual([shown.voice, shown.meetingVoice], ['quartz', 'cinder']);
  assert.ok(shown.voices.includes('cinder'));
  assert.equal(readEnv(root).SMITLINE_MEETING_VOICE, 'cinder');

  run = await runCli(['setup', 'voice', '--meeting', 'default', '--root', root]);
  assert.equal(run.code, 0, run.stderr);
  shown = JSON.parse(run.stdout);
  assert.deepEqual([shown.voice, shown.meetingVoice], ['quartz', 'quartz']);
  assert.equal(await fs.readFile(path.join(root, '.env'), 'utf8'), 'SMITLINE_VOICE=quartz\n');

  const bad = await runCli(['setup', 'voice', '--meeting', 'alloy', '--root', root]);
  assert.equal(bad.code, 2);
  assert.match(bad.stderr, /--meeting must be one of/);
  assert.equal(readEnv(root).SMITLINE_MEETING_VOICE, undefined);

  run = await runCli(['setup', 'set', 'SMITLINE_MEETING_VOICE', 'vesper', '--root', root]);
  assert.equal(run.code, 0, run.stderr);
  assert.equal(readEnv(root).SMITLINE_MEETING_VOICE, 'vesper');
});
