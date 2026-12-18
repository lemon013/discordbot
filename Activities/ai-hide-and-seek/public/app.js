const $ = (selector) => document.querySelector(selector);
const canvas = $('#canvas');
const context = canvas.getContext('2d');
const state = { code: null, playerId: null, room: null, local: [], current: null, markMode: false, lastSignature: '' };
const colors = ['#172033', '#d85070', '#f0a443', '#52a870', '#5285cc', '#8452b8'];

function api(path, options = {}) {
  return fetch(path, { headers: { 'content-type': 'application/json' }, ...options }).then(async (response) => {
    const data = await response.json(); if (!response.ok) throw new Error(data.error || '通信に失敗しました。'); return data;
  });
}
function name() { return $('#name').value.trim() || 'プレイヤー'; }
function saveSession() { localStorage.setItem('ai-hide-and-seek', JSON.stringify({ code: state.code, playerId: state.playerId, name: name() })); }
function clearCanvas() { context.fillStyle = '#f8f0d9'; context.fillRect(0, 0, canvas.width, canvas.height); }
function drawStroke(stroke) { const points = stroke.points; if (!points?.length) return; context.strokeStyle = stroke.color; context.lineWidth = stroke.width; context.lineCap = 'round'; context.lineJoin = 'round'; context.beginPath(); context.moveTo(points[0].x * canvas.width, points[0].y * canvas.height); for (const point of points.slice(1)) context.lineTo(point.x * canvas.width, point.y * canvas.height); context.stroke(); }
function renderCanvas() { clearCanvas(); for (const stroke of [...(state.room?.strokes || []), ...state.local]) drawStroke(stroke); }
function position(event) { const rect = canvas.getBoundingClientRect(); const point = event.touches?.[0] || event; return { x: Math.max(0, Math.min(1, (point.clientX - rect.left) / rect.width)), y: Math.max(0, Math.min(1, (point.clientY - rect.top) / rect.height)) }; }
function canDraw() { return state.room?.phase === 'draw'; }
function setError(message = '') { $('#entry-error').textContent = message; }
function timeText() { const room = state.room; if (room?.phase === 'mark') return '場所を確定'; if (!room?.endsAt) return room?.phase === 'lobby' ? '準備中' : ''; const seconds = Math.max(0, Math.ceil((room.endsAt - Date.now()) / 1000)); return room.phase === 'draw' ? `のこり ${seconds}秒` : room.phase === 'find' ? `探索 ${seconds}秒` : '結果発表'; }

function render() {
  const room = state.room; if (!room) return;
  $('#timer').textContent = timeText(); $('#theme').textContent = room.prompt?.theme || '参加者を待っています';
  $('#room-info').textContent = `部屋コード: ${room.code}`;
  const finder = room.players.find((entry) => entry.id === room.finderId);
  const selfFinder = room.finderId === state.playerId;
  $('#role').textContent = room.phase === 'lobby' ? '3人以上集まったら、ホストがゲームを開始します。' : room.phase === 'draw' ? (selfFinder ? 'あなたは「さがす役」。お題は見ない・聞かないで、背景づくりを手伝おう。' : `隠し物は「${room.prompt.target}」。さがす役に口で言わず、背景に紛れ込ませよう！`) : room.phase === 'mark' ? (room.hostId === state.playerId ? '描画を確認して、隠し物の位置をキャンバス上で1回クリックして確定してください。' : 'ホストが隠し物の場所を確定しています。') : room.phase === 'find' ? (selfFinder ? '隠し物があると思う位置をキャンバス上でクリック！' : `${finder?.name || 'さがす役'} が隠し物を探しています。`) : '結果を確認しよう。';
  $('#players').innerHTML = room.players.map((entry) => `<li>${escapeHtml(entry.name)}${entry.id === room.hostId ? '<span class="badge">ホスト</span>' : ''}${entry.id === room.finderId ? '<span class="badge">さがす役</span>' : ''}</li>`).join('');
  $('#start').hidden = !(room.phase === 'lobby' && room.hostId === state.playerId); $('#start').disabled = room.players.length < 3;
  $('#rematch').hidden = !(room.phase === 'result' && room.hostId === state.playerId);
  $('#close-room').hidden = room.hostId !== state.playerId;
  $('#scan-count').textContent = `${room.scans.length} / 3`; const latest = room.scans.at(-1); $('#scan-message').textContent = latest ? `AI: ${latest.reason}` : 'AIはまだ絵を見ていません。';
  const isHost = room.hostId === state.playerId;
  $('#scan-button').hidden = !isHost; $('#scan-button').disabled = room.phase !== 'draw' || room.scans.length >= 3;
  $('#mark-button').hidden = !isHost || room.phase !== 'mark';
  $('#mark-button').textContent = state.markMode ? 'キャンバスをクリックして確定する' : '隠し物の場所を確定する'; canvas.parentElement.classList.toggle('finding', room.phase === 'find' && selfFinder || state.markMode);
  $('#scan-layer').innerHTML = room.scans.map((scan) => `<div class="scan-pin" style="left:${scan.position.x * 100}%;top:${scan.position.y * 100}%">AI</div>`).join('');
  if (room.phase === 'result' && room.result) {
    const win = room.result.humanFound && !room.result.aiFound; $('#result').innerHTML = `<strong>${win ? '人間チームの勝ち！' : '今回はAIの勝ち！'}</strong><br>人間: ${room.result.humanFound ? '発見成功' : '見つけられなかった'} ／ AI: ${room.result.aiFound ? '発見してしまった' : '見つけられなかった'}`;
    if (room.targetPosition) $('#scan-layer').innerHTML += `<div class="scan-pin target" style="left:${room.targetPosition.x * 100}%;top:${room.targetPosition.y * 100}%">正解</div>`;
  } else $('#result').textContent = room.targetPosition ? '隠し物の場所は記録済みです。' : 'ゲーム開始を待っています。';
  renderCanvas();
}
function escapeHtml(value) { return String(value).replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char])); }
function leaveRoom(message = '') { state.code = null; state.playerId = null; state.room = null; state.local = []; localStorage.removeItem('ai-hide-and-seek'); $('#game').hidden = true; $('#entry').hidden = false; setError(message); }
async function refresh() { if (!state.code) return; try { const room = await api(`/api/rooms/${state.code}?playerId=${encodeURIComponent(state.playerId)}`); const signature = JSON.stringify([room.strokes.length, room.phase, room.scans.length, room.endsAt, room.finderGuess]); state.room = room; if (signature !== state.lastSignature) { state.lastSignature = signature; render(); } else $('#timer').textContent = timeText(); } catch (error) { if (error.message === '部屋が見つかりません。') leaveRoom('ホストが部屋を閉じました。'); else $('#result').textContent = error.message; } }
async function create() { setError(); try { const data = await api('/api/rooms', { method: 'POST', body: JSON.stringify({ name: name() }) }); state.code = data.code; state.playerId = data.playerId; saveSession(); $('#entry').hidden = true; $('#game').hidden = false; await refresh(); } catch (error) { setError(error.message); } }
async function join() { setError(); const code = $('#room-code').value.trim().toUpperCase(); if (!/^[A-F0-9]{6}$/.test(code)) return setError('6文字の部屋コードを入力してください。'); try { const data = await api(`/api/rooms/${code}/join`, { method: 'POST', body: JSON.stringify({ name: name(), playerId: '' }) }); state.code = code; state.playerId = data.playerId; saveSession(); $('#entry').hidden = true; $('#game').hidden = false; await refresh(); } catch (error) { setError(error.message); } }
async function sendStroke(stroke) { state.local.push(stroke); renderCanvas(); try { await api(`/api/rooms/${state.code}/draw`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId, stroke }) }); state.local = state.local.filter((entry) => entry !== stroke); await refresh(); } catch (error) { state.local = state.local.filter((entry) => entry !== stroke); $('#result').textContent = error.message; renderCanvas(); } }

$('#create').addEventListener('click', create); $('#join').addEventListener('click', join);
$('#copy-room').addEventListener('click', async () => { try { await navigator.clipboard.writeText(state.code); $('#copy-room').textContent = 'コピーしました'; setTimeout(() => { $('#copy-room').textContent = '部屋コードをコピー'; }, 1500); } catch { $('#result').textContent = `部屋コード: ${state.code}`; } });
$('#start').addEventListener('click', async () => { try { await api(`/api/rooms/${state.code}/start`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId }) }); await refresh(); } catch (error) { $('#result').textContent = error.message; } });
$('#rematch').addEventListener('click', async () => { try { await api(`/api/rooms/${state.code}/rematch`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId }) }); await refresh(); } catch (error) { $('#result').textContent = error.message; } });
$('#close-room').addEventListener('click', async () => { if (!confirm('この部屋を閉じます。参加者全員が退出になります。')) return; try { await api(`/api/rooms/${state.code}/close`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId }) }); leaveRoom('部屋を閉じました。'); } catch (error) { $('#result').textContent = error.message; } });
$('#scan-button').addEventListener('click', async () => { try { $('#scan-button').disabled = true; $('#scan-message').textContent = 'AIが絵を調べています…'; const image = canvas.toDataURL('image/png'); await api(`/api/rooms/${state.code}/scan`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId, image }) }); await refresh(); } catch (error) { $('#result').textContent = error.message; await refresh(); } });
$('#mark-button').addEventListener('click', () => { state.markMode = !state.markMode; render(); });
canvas.addEventListener('pointerdown', (event) => { if (!canDraw() && !(state.room?.phase === 'find' && state.room.finderId === state.playerId) && !state.markMode) return; const at = position(event); if (state.markMode) { api(`/api/rooms/${state.code}/mark-target`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId, position: at }) }).then(() => { state.markMode = false; refresh(); }).catch((error) => { $('#result').textContent = error.message; }); return; } if (state.room.phase === 'find') { api(`/api/rooms/${state.code}/guess`, { method: 'POST', body: JSON.stringify({ playerId: state.playerId, position: at }) }).then(refresh).catch((error) => { $('#result').textContent = error.message; }); return; } canvas.setPointerCapture(event.pointerId); state.current = { points: [at], color: $('#color').value, width: Number($('#width').value) }; });
canvas.addEventListener('pointermove', (event) => { if (!state.current) return; state.current.points.push(position(event)); renderCanvas(); drawStroke(state.current); });
canvas.addEventListener('pointerup', () => { if (!state.current) return; const stroke = state.current; state.current = null; if (stroke.points.length >= 2) sendStroke(stroke); });
setInterval(refresh, 1200);
const saved = JSON.parse(localStorage.getItem('ai-hide-and-seek') || 'null'); if (saved?.code && saved?.playerId) { state.code = saved.code; state.playerId = saved.playerId; $('#name').value = saved.name || ''; $('#entry').hidden = true; $('#game').hidden = false; refresh(); }
