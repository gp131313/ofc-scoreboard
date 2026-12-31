// Победные звуки (index.html): фанфары раунда и серии.
// Запуск: node tests/test_win_sound.js
// Звук проверяем на моке AudioContext: какие ноты и когда запланированы, и когда звук молчит.
const fs = require('fs');
const path = require('path');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const src = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const i1 = src.indexOf('/* ── победные звуки');
const i2 = src.indexOf('var pubPrev = null;');
if (i1 < 0 || i2 < 0 || i2 < i1) { console.log('FAIL не найден блок победных звуков'); process.exit(1); }
const frag = src.slice(i1, i2);

let bad = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) bad++;
  console.log((ok ? 'PASS' : 'FAIL') + ' ' + name + (ok ? '' : ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)));
};

function makeCtx() {
  const notes = [];
  const ctx = {
    currentTime: 10,
    state: 'running',
    destination: {},
    resume() {},
    createOscillator() {
      const o = { type: '', frequency: { value: 0 }, connect() {}, start(t) { this._t = t; }, stop(t) { this._stop = t; } };
      notes.push(o);
      return o;
    },
    createGain() {
      return { gain: { setValueAtTime() {}, linearRampToValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {} };
    },
  };
  return { ctx, notes };
}

let cur = makeCtx();
const state = { cur: { dealId: 0 }, closed: [] };
const ensureAudio = () => cur.ctx;
const api = new Function('state', 'ensureAudio', frag + '\nreturn { playWinSound, noteRoundWin, noteSeriesWin, sample: null };');
const env = api(state, ensureAudio);

// 1. Фанфара раунда: три подъёма + аккорд, все ноты после currentTime
env.playWinSound('round');
eq('round: 6 нот', cur.notes.length, 6);
eq('round: первые три — до-ми-соль вверх', cur.notes.slice(0, 3).map(o => Math.round(o.frequency.value)), [659, 784, 1047]);
eq('round: старты монотонно растут', cur.notes.slice(0, 3).map(o => +o._t.toFixed(2)), [10.01, 10.11, 10.21]);
const lastStop = Math.max(...cur.notes.map(o => o._stop));
if (lastStop - 10 > 1.1 || lastStop - 10 < 0.6) { bad++; console.log('FAIL round: длительность вне 0.6..1.1 c: ' + (lastStop - 10)); }

// 2. Фанфары серии: восходящая гамма + до-мажорный аккорд + бас
cur = makeCtx();
env.playWinSound('series');
eq('series: 9 нот', cur.notes.length, 9);
eq('series: бас 130.81 синусом', [Math.round(cur.notes[8].frequency.value), cur.notes[8].type], [131, 'sine']);
const dS = Math.max(...cur.notes.map(o => o._stop)) - 10;
if (dS < 1.4 || dS > 1.9) { bad++; console.log('FAIL series: длительность вне 1.4..1.9 c: ' + dS); }

// 3. noteRoundWin: один раз на раунд, повторный показ итогов молчит
cur = makeCtx();
state.cur.dealId = 0;
env.noteRoundWin();
eq('dealId 0 — молчит', cur.notes.length, 0);
state.cur.dealId = 500;
env.noteRoundWin();
eq('новый раунд — звук', cur.notes.length, 6);
env.noteRoundWin();
eq('повторный показ итогов — молчит', cur.notes.length, 6);
state.cur.dealId = 501;
env.noteRoundWin();
eq('следующий раунд — звук', cur.notes.length, 12);

// 4. noteSeriesWin: первый вызов только запоминает, рост closed — фанфары серии
cur = makeCtx();
const frag2 = frag;   // состояние переменных свежее в новом окружении
const env2 = api(state, ensureAudio);
env2.noteSeriesWin();
eq('первый вызов серии — молчит', cur.notes.length, 0);
state.closed.push({id: 1});
env2.noteSeriesWin();
eq('серия закрыта — звук', cur.notes.length, 9);
env2.noteSeriesWin();
eq('без роста closed — молчит', cur.notes.length, 9);
state.closed.push({id: 2});
env2.noteSeriesWin();
eq('вторая серия — звук', cur.notes.length, 18);

// 5. Нет AudioContext — тишина без падений
cur = makeCtx();
const env3 = api(state, () => null);
env3.playWinSound('series');
env3.noteSeriesWin();
console.log('PASS нет AudioContext — без исключений');

console.log(bad ? '\nПРОВАЛОВ: ' + bad : '\nПОБЕДНЫЕ ЗВУКИ OK');
process.exit(bad ? 1 : 0);
