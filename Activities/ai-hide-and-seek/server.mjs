import { createServer } from 'node:http';
import { existsSync, readFileSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { extname, join, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';
import { randomBytes, randomUUID } from 'node:crypto';

const root = fileURLToPath(new URL('.', import.meta.url));
const publicRoot = join(root, 'public');

// Keep the Activity key on this server. The browser never receives it.
const envFile = join(root, '.env');
if (existsSync(envFile)) {
  for (const line of readFileSync(envFile, 'utf8').split(/\r?\n/)) {
    const match = line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$/);
    if (match && !(match[1] in process.env)) process.env[match[1]] = match[2].replace(/^['"]|['"]$/g, '');
  }
}
const port = Number(process.env.PORT || 3000);
const rooms = new Map();
const ROUND_MS = 3 * 60 * 1000;
const FIND_MS = 35 * 1000;
const ROOM_TTL_MS = 90 * 60 * 1000;
const FINISHED_TTL_MS = 15 * 60 * 1000;
const MAX_IMAGE_BYTES = 3_000_000;
const prompts = [
  ['夜の遊園地', '赤いペンギン'], ['海底の図書館', '黄色い長靴'],
  ['宇宙のコンビニ', '緑のりんご'], ['雲の上の運動会', '紫のたこ'],
  ['魔法学校の食堂', '青いきのこ'], ['恐竜の温泉街', 'ピンクのかさ'],
];

function json(response, status, body) {
  response.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  response.end(JSON.stringify(body));
}

function text(response, status, body) {
  response.writeHead(status, { 'content-type': 'text/plain; charset=utf-8' });
  response.end(body);
}

async function bodyOf(request, limit = 100_000) {
  let raw = '';
  for await (const chunk of request) {
    raw += chunk;
    if (Buffer.byteLength(raw) > limit) throw new Error('入力が大きすぎます。');
  }
  try { return raw ? JSON.parse(raw) : {}; } catch { throw new Error('入力形式が正しくありません。'); }
}

function roomCode() {
  return randomBytes(3).toString('hex').toUpperCase();
}

function cleanName(value) {
  return String(value || 'プレイヤー').replace(/[<>]/g, '').trim().slice(0, 24) || 'プレイヤー';
}

function newRoom(hostName) {
  let code;
  do { code = roomCode(); } while (rooms.has(code));
  const host = { id: randomUUID(), name: cleanName(hostName), joinedAt: Date.now() };
  const room = {
    code, hostId: host.id, players: [host], strokes: [], scans: [], prompt: null,
    finderId: null, targetPosition: null, finderGuess: null, phase: 'lobby',
    endsAt: null, lastTouched: Date.now(), finishedAt: null,
  };
  rooms.set(code, room);
  return { room, player: host };
}

function advance(room) {
  const now = Date.now();
  if (room.phase === 'draw' && now >= room.endsAt) {
    if (room.targetPosition) { room.phase = 'find'; room.endsAt = now + FIND_MS; }
    else { room.phase = 'mark'; room.endsAt = null; }
  }
  if (room.phase === 'find' && (room.finderGuess || now >= room.endsAt)) {
    room.phase = 'result'; room.finishedAt = now;
  }
}

function player(room, id) {
  return room.players.find((entry) => entry.id === id);
}

function distance(a, b) {
  return Math.hypot(a.x - b.x, a.y - b.y);
}

function snapshot(room, playerId) {
  advance(room);
  const current = player(room, playerId);
  if (!current) return null;
  const isFinder = room.finderId === playerId;
  const result = room.phase === 'result' && room.targetPosition ? {
    humanFound: Boolean(room.finderGuess && distance(room.finderGuess, room.targetPosition) <= 0.12),
    aiFound: room.scans.some((scan) => scan.position && distance(scan.position, room.targetPosition) <= 0.14),
  } : null;
  return {
    code: room.code, player: current, hostId: room.hostId,
    players: room.players, strokes: room.strokes, scans: room.scans,
    phase: room.phase, endsAt: room.endsAt, finderId: room.finderId,
    prompt: room.prompt && (!isFinder || room.phase === 'result') ? room.prompt : room.prompt ? { theme: room.prompt.theme } : null,
    targetPosition: room.phase === 'result' ? room.targetPosition : null,
    finderGuess: room.finderGuess, result,
  };
}

function point(value) {
  const x = Number(value?.x); const y = Number(value?.y);
  return Number.isFinite(x) && Number.isFinite(y) && x >= 0 && x <= 1 && y >= 0 && y <= 1 ? { x, y } : null;
}

async function aiScan(room, image) {
  const base64 = String(image || '').replace(/^data:image\/png;base64,/, '');
  if (!base64 || Buffer.byteLength(base64, 'base64') > MAX_IMAGE_BYTES) throw new Error('キャンバス画像が大きすぎます。');
  const provider = (process.env.ACTIVITY_AI_PROVIDER || 'groq').toLowerCase();
  const instruction = `あなたはお絵描きゲームの画像認識AIです。テーマは「${room.prompt.theme}」。画像内から「${room.prompt.target}」を探してください。画像の左上をx=0,y=0、右下をx=1,y=1として、もっともありそうな場所を選んでください。JSONだけを返してください。形式: {"x":0.5,"y":0.5,"reason":"短い日本語の理由"}。見つからない時も推測位置を返してください。`;
  let response; let raw;
  if (provider === 'groq') {
    const key = process.env.ACTIVITY_GROQ_API_KEY || process.env.GROQ_API_KEY;
    if (!key) throw new Error('ActivityサーバーにACTIVITY_GROQ_API_KEYが設定されていません。');
    const model = process.env.ACTIVITY_GROQ_MODEL || 'qwen/qwen3.8-27b';
    response = await fetch('https://api.groq.com/openai/v1/chat/completions', {
      method: 'POST', headers: { 'content-type': 'application/json', authorization: `Bearer ${key}` },
      body: JSON.stringify({ model, messages: [{ role: 'user', content: [{ type: 'text', text: instruction }, { type: 'image_url', image_url: { url: `data:image/png;base64,${base64}` } }] }], response_format: { type: 'json_object' }, temperature: 0.2, max_completion_tokens: 180 }),
      signal: AbortSignal.timeout(45_000),
    });
    if (!response.ok) throw new Error('GroqのAIスキャンに失敗しました。キー・画像対応モデル・利用上限を確認してください。');
    const data = await response.json(); raw = data.choices?.[0]?.message?.content || '';
  } else if (provider === 'gemini') {
    const key = process.env.ACTIVITY_GEMINI_API_KEY || process.env.GEMINI_API_KEY;
    if (!key) throw new Error('ActivityサーバーにACTIVITY_GEMINI_API_KEYが設定されていません。');
    const model = process.env.ACTIVITY_GEMINI_MODEL || 'gemini-2.5-flash';
    response = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`, {
      method: 'POST', headers: { 'content-type': 'application/json', 'x-goog-api-key': key },
      body: JSON.stringify({ contents: [{ role: 'user', parts: [{ text: instruction }, { inline_data: { mime_type: 'image/png', data: base64 } }] }], generationConfig: { responseMimeType: 'application/json', maxOutputTokens: 180 } }),
      signal: AbortSignal.timeout(45_000),
    });
    if (!response.ok) throw new Error('GeminiのAIスキャンに失敗しました。キー・モデル・利用上限を確認してください。');
    const data = await response.json(); raw = data.candidates?.[0]?.content?.parts?.map((part) => part.text || '').join('') || '';
  } else {
    throw new Error('ACTIVITY_AI_PROVIDER は groq または gemini を指定してください。');
  }
  let parsed;
  try { parsed = JSON.parse(raw); } catch { throw new Error('AIスキャンの結果を読み取れませんでした。'); }
  const position = point(parsed);
  if (!position) throw new Error('AIスキャンの位置情報が不正です。');
  return { position, reason: String(parsed.reason || 'ここが怪しいです。').slice(0, 80) };
}

async function api(request, response, path) {
  const parts = path.split('/').filter(Boolean);
  if (request.method === 'POST' && path === '/api/rooms') {
    const data = await bodyOf(request); const { room, player } = newRoom(data.name);
    return json(response, 201, { code: room.code, playerId: player.id });
  }
  const code = parts[2]; const room = code && rooms.get(code);
  if (!room) return json(response, 404, { error: '部屋が見つかりません。' });
  room.lastTouched = Date.now(); advance(room);
  if (request.method === 'GET' && parts.length === 3) {
    const playerId = new URL(request.url, 'http://local').searchParams.get('playerId');
    const state = snapshot(room, playerId);
    return state ? json(response, 200, state) : json(response, 403, { error: 'この部屋の参加者ではありません。' });
  }
  const data = await bodyOf(request, MAX_IMAGE_BYTES + 100_000);
  if (request.method === 'POST' && parts[3] === 'join') {
    if (room.phase !== 'lobby') return json(response, 400, { error: 'このゲームはすでに始まっています。' });
    if (room.players.length >= 6) return json(response, 400, { error: 'この部屋は満員です。' });
    const joined = { id: randomUUID(), name: cleanName(data.name), joinedAt: Date.now() };
    room.players.push(joined);
    return json(response, 201, { code: room.code, playerId: joined.id });
  }
  const current = player(room, data.playerId);
  if (!current) return json(response, 403, { error: 'この部屋の参加者ではありません。' });
  if (request.method === 'POST' && parts[3] === 'close') {
    if (room.hostId !== current.id) return json(response, 403, { error: '部屋を閉じられるのはホストだけです。' });
    rooms.delete(room.code); return json(response, 200, { ok: true });
  }
  if (request.method === 'POST' && parts[3] === 'start') {
    if (room.hostId !== current.id) return json(response, 403, { error: '開始できるのはホストだけです。' });
    if (room.players.length < 3) return json(response, 400, { error: '3人以上で開始してください。' });
    const [theme, target] = prompts[Math.floor(Math.random() * prompts.length)];
    room.prompt = { theme, target };
    // The host confirms the exact location, so they must always know the secret.
    const finderCandidates = room.players.filter((entry) => entry.id !== room.hostId);
    room.finderId = finderCandidates[Math.floor(Math.random() * finderCandidates.length)].id;
    room.strokes = []; room.scans = []; room.targetPosition = null; room.finderGuess = null;
    room.phase = 'draw'; room.endsAt = Date.now() + ROUND_MS;
    return json(response, 200, snapshot(room, current.id));
  }
  if (request.method === 'POST' && parts[3] === 'draw') {
    if (room.phase !== 'draw') return json(response, 400, { error: '描画時間ではありません。' });
    const stroke = data.stroke;
    if (!Array.isArray(stroke?.points) || stroke.points.length < 2 || stroke.points.length > 300) return json(response, 400, { error: '線の情報が正しくありません。' });
    const points = stroke.points.map(point); if (points.some((entry) => !entry)) return json(response, 400, { error: '線の座標が正しくありません。' });
    room.strokes.push({ points, color: /^#[0-9a-f]{6}$/i.test(stroke.color || '') ? stroke.color : '#172033', width: Math.min(30, Math.max(1, Number(stroke.width) || 5)) });
    if (room.strokes.length > 3000) room.strokes.splice(0, 300);
    return json(response, 202, { ok: true });
  }
  if (request.method === 'POST' && parts[3] === 'mark-target') {
    if (room.phase !== 'mark' || room.hostId !== current.id) return json(response, 400, { error: '描画終了後、隠し場所を確定できるのはホストだけです。' });
    const marked = point(data.position); if (!marked) return json(response, 400, { error: '位置が正しくありません。' });
    room.targetPosition = marked; room.phase = 'find'; room.endsAt = Date.now() + FIND_MS;
    return json(response, 200, { ok: true });
  }
  if (request.method === 'POST' && parts[3] === 'scan') {
    if (room.phase !== 'draw') return json(response, 400, { error: '描画時間中だけスキャンできます。' });
    if (room.hostId !== current.id) return json(response, 403, { error: 'AIスキャンを実行できるのはホストだけです。' });
    if (room.scans.length >= 3) return json(response, 400, { error: 'AIスキャンは3回までです。' });
    const scan = await aiScan(room, data.image);
    room.scans.push({ ...scan, at: Date.now() }); return json(response, 200, scan);
  }
  if (request.method === 'POST' && parts[3] === 'guess') {
    if (room.phase !== 'find' || room.finderId !== current.id) return json(response, 400, { error: 'さがす役だけが探索時間中に回答できます。' });
    const guess = point(data.position); if (!guess) return json(response, 400, { error: '位置が正しくありません。' });
    room.finderGuess = guess; advance(room); return json(response, 200, snapshot(room, current.id));
  }
  if (request.method === 'POST' && parts[3] === 'rematch') {
    if (room.hostId !== current.id) return json(response, 403, { error: 'もう一回を開始できるのはホストだけです。' });
    if (room.phase !== 'result') return json(response, 400, { error: '結果発表後にもう一回を開始できます。' });
    room.strokes = []; room.scans = []; room.prompt = null; room.finderId = null;
    room.targetPosition = null; room.finderGuess = null; room.phase = 'lobby'; room.endsAt = null; room.finishedAt = null;
    return json(response, 200, snapshot(room, current.id));
  }
  return json(response, 404, { error: '見つからない操作です。' });
}

const mime = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml' };
const server = createServer(async (request, response) => {
  try {
    const url = new URL(request.url, 'http://local');
    if (url.pathname.startsWith('/api/')) return await api(request, response, url.pathname);
    const requested = url.pathname === '/' ? 'index.html' : url.pathname.slice(1);
    const file = normalize(join(publicRoot, requested));
    if (!file.startsWith(publicRoot)) return text(response, 403, 'Forbidden');
    const content = await readFile(file);
    response.writeHead(200, { 'content-type': mime[extname(file)] || 'application/octet-stream', 'cache-control': 'no-store' }); response.end(content);
  } catch (error) {
    if (error?.code === 'ENOENT') return text(response, 404, 'Not found');
    console.error('Activity request failed:', error.message); json(response, 400, { error: error.message || '処理に失敗しました。' });
  }
});

setInterval(() => {
  const now = Date.now();
  for (const [code, room] of rooms) {
    const ttl = room.phase === 'result' ? FINISHED_TTL_MS : ROOM_TTL_MS;
    if (now - room.lastTouched > ttl) rooms.delete(code);
  }
}, 60_000).unref();
server.listen(port, () => console.log(`AIかくれんぼ: http://localhost:${port}`));
