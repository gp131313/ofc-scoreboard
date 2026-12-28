// Регресс ядра правил: эталонная раздача + краевые роялти/фол/колесо.
// Запуск: node tests/core_regress.js   (ядро вырезается из index.html — RANKS..calculateDeal)
const fs = require('fs');
const path = require('path');
const os = require('os');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const src = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const i1 = src.indexOf('const RANKS');
const i2 = src.indexOf('function calculateDeal');
const i3 = src.indexOf('\nfunction ', i2 + 10);
const frag = src.slice(i1, i3) + '\nmodule.exports = { calculateDeal, evalHand, pairResult };';
const coreFile = path.join(os.tmpdir(), 'ofc_core_regress.js');
fs.writeFileSync(coreFile, frag);
const { calculateDeal, evalHand, pairResult } = require(coreFile);

let bad = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) bad++;
  console.log((ok ? 'PASS' : 'FAIL') + ' ' + name + (ok ? '' : ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)));
};
// валидная рука (assert), читается роялти линии
const hand = (top, mid, bot) => {
  const ev = evalHand({ top, mid, bot });
  if (!ev.valid) { bad++; console.log('FAIL рука невалидна: ' + JSON.stringify({top, mid, bot}) + ' foul=' + ev.foul); }
  return ev;
};

// ── Эталонная раздача 20.12.2026 ──
const reg = calculateDeal([
  {top:['4h','4d','3h'], mid:['8c','5c','Ah','Kd','Kh'], bot:['Jc','Td','9h','8d','7h']},
  {top:['9c','As','Qh'], mid:['5d','Kc','3c','5h','Ac'], bot:['7s','5s','Qs','3s','6s']},
  {top:['Ad','7d','2c'], mid:['Qd','Js','Ks','2s','Jh'], bot:['7c','9s','Ts','6h','8h']},
  {top:['8s','Jd','3d'], mid:['6d','2h','2d','9d','4s'], bot:['6c','Qc','4c','Th','Tc']}
]);
eq('регресс scores', reg.scores, [13, 14, -1, -26]);
eq('регресс royalties', reg.evs.map(e => e.royal), [2, 4, 2, 0]);
eq('регресс сумма 0', reg.scores.reduce((a, b) => a + b, 0), 0);

// ── Роялти верхней линии (mid=стрит 6, bot=флеш J — валидно; royal читается по линии) ──
const MID = ['2h','3d','4c','5s','6h'];          // стрит 6-high
const BOTF = ['7h','8h','9h','Th','Jh'];         // флеш J-high
const royalTop = (top) => hand(top, MID, BOTF).lines.top.royal;
eq('55 пара top = 0', royalTop(['5h','5d','2c']), 0);
eq('66 пара top = 1', royalTop(['6h','6d','2c']), 1);
eq('AA пара top = 9', royalTop(['Ah','Ad','2c']), 9);
eq('AAA сет top = 22', royalTop(['Ah','Ad','Ac']), 22);
eq('222 сет top = 10', royalTop(['2h','2d','2c']), 10);

// ── РФ по линиям ──
eq('RF mid = 50', hand(['2h','3h','4h'], ['Ah','Kh','Qh','Jh','Th'], ['As','Ks','Qs','Js','Ts']).lines.mid.royal, 50);
eq('RF bot = 25', hand(['2h','3h','4h'], ['3d','4h','5c','6s','8h'], ['Ah','Kh','Qh','Jh','Th']).lines.bot.royal, 25);

// ── Колесо A2345 (5-high) проигрывает 23456 (6-high); top/mid ничейны ──
const wres = calculateDeal([
  {top:['2c','3c','4c'], mid:['2d','3h','4s','5d','7h'], bot:['Ah','2h','3d','4h','5h']},
  {top:['2c','3c','4c'], mid:['2d','3h','4s','5d','7h'], bot:['2s','3c','4d','5c','6s']}
]);
const w = wres.pairs[0];
eq('колесо: si = -1 + (r0 - r1)', w.si, -1 + (wres.evs[0].royal - wres.evs[1].royal));
eq('колесо уступает 6-high (si<0)', w.si < 0, true);

// ── Фол: mid (хай-кард 7) слабее top (пара 9) → −6 каждому из трёх ──
const foul = calculateDeal([
  {top:['9h','9d','8h'], mid:['2c','3h','4d','5s','7c'], bot:['Ah','Kh','Qh','Jh','Th']},
  {top:['Ah','Ad','Ac'], mid:['9h','Th','Jh','Qh','Kh'], bot:['As','Ks','Qs','Js','Ts']},
  {top:['Ah','Ad','Ac'], mid:['9h','Th','Jh','Qh','Kh'], bot:['As','Ks','Qs','Js','Ts']},
  {top:['Ah','Ad','Ac'], mid:['9h','Th','Jh','Qh','Kh'], bot:['As','Ks','Qs','Js','Ts']}
]);
eq('фол: valid=false', foul.evs[0].valid, false);
eq('фол: royal=0', foul.evs[0].royal, 0);
eq('фол: -6 каждому (итого -18)', foul.scores, [-18, 6, 6, 6]);
eq('фол: сумма 0', foul.scores.reduce((a, b) => a + b, 0), 0);

console.log(bad === 0 ? '── РЕГРЕСС ЯДРА OK' : '── ПРОВАЛОВ: ' + bad);
process.exit(bad ? 1 : 0);
