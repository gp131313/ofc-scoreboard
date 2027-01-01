// Тест Pineapple-режима в ядре: расчёт только между участниками серии.
// Запуск: node tests/test_pineapple.js   (ядро вырезается из index.html — RANKS..calculateDeal)
const fs = require('fs');
const path = require('path');
const os = require('os');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const src = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const i1 = src.indexOf('const RANKS');
const i2 = src.indexOf('function calculateDeal');
const i3 = src.indexOf('\nfunction ', i2 + 10);
const frag = src.slice(i1, i3) + '\nmodule.exports = { calculateDeal, evalHand, pairResult };';
const coreFile = path.join(os.tmpdir(), 'ofc_pineapple_core.js');
fs.writeFileSync(coreFile, frag);
const { calculateDeal, evalHand } = require(coreFile);

let bad = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) bad++;
  console.log((ok ? 'PASS' : 'FAIL') + ' ' + name + (ok ? '' : ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)));
};
const hands = [
  {top:['4h','4d','3h'], mid:['8c','5c','Ah','Kd','Kh'], bot:['Jc','Td','9h','8d','7h']},
  {top:['9c','As','Qh'], mid:['5d','Kc','3c','5h','Ac'], bot:['7s','5s','Qs','3s','6s']},
  {top:['Ad','7d','2c'], mid:['Qd','Js','Ks','2s','Jh'], bot:['7c','9s','Ts','6h','8h']},
  {top:['8s','Jd','3d'], mid:['6d','2h','2d','9d','4s'], bot:['6c','Qc','4c','Th','Tc']},
];

// без списка участников — прежнее поведение (все 4)
const all = calculateDeal(hands);
eq('без act: 4 игрока, 6 пар', all.pairs.length, 6);
eq('без act: scores', all.scores, [13, 14, -1, -26]);

// Pineapple: участвуют 0,1,2 — 4-й (индекс 3) в счёт не попадает
const p3 = calculateDeal(hands, [0,1,2]);
eq('act [0,1,2]: 3 пары', p3.pairs.length, 3);
eq('act [0,1,2]: 4-й в парах не участвует', p3.pairs.some(p => p.i === 3 || p.j === 3), false);
eq('act [0,1,2]: очки 4-го = 0', p3.scores[3], 0);
eq('act [0,1,2]: сумма 0', p3.scores.reduce((a, b) => a + b, 0), 0);
// scores каждого = сумма его очков по парам; из полной разборки выпали только пары с 4-м
const byPairs = Array(4).fill(0);
p3.pairs.forEach(p => { byPairs[p.i] += p.si; byPairs[p.j] -= p.si; });
eq('act [0,1,2]: scores согласованы с парами', p3.scores, byPairs);
const drop = all.pairs.filter(p => p.i === 3 || p.j === 3);
eq('act [0,1,2]: выпали ровно пары с 4-м (3 штуки)', drop.length, 3);
eq('act [0,1,2]: 0-й потерял ровно пары с 4-м', p3.scores[0], 13 - drop.reduce((a, p) => a + (p.i === 0 ? p.si : p.j === 0 ? -p.si : 0), 0));

// два участника — одна пара
const p2 = calculateDeal(hands, [0,1]);
eq('act [0,1]: 1 пара', p2.pairs.length, 1);
eq('act [0,1]: у прочих 0', [p2.scores[2], p2.scores[3]], [0, 0]);

// act с мусором за границами — отфильтровывается, без падения
const pbad = calculateDeal(hands, [0,1,3,99,-2]);
eq('act с мусором: пары только 0,1,3', pbad.pairs.map(p => p.i + '-' + p.j), ['0-1','0-3','1-3']);

if (bad) { console.log('── ПРОВАЛЫ: ' + bad); process.exit(1); }
console.log('── PINEAPPLE ЯДРО OK');
