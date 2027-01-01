// Тест фэнтези-лэнда: вход QQ+ / сет, удержание — только сет наверху или каре+ внизу.
// Запуск: node tests/test_fantasy_stay.js   (ядро вырезается из index.html — RANKS..fantasyNow)
const fs = require('fs');
const path = require('path');
const os = require('os');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const src = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const i1 = src.indexOf('const RANKS');
const i2 = src.indexOf('function evalHandsForUi');
const frag = src.slice(i1, i2) + '\nvar state = { deals: [] };\nmodule.exports = { earnsFantasy, fantasyList, prevFantasy, evalHand, state };';
const coreFile = path.join(os.tmpdir(), 'ofc_fantasy_stay_core.js');
fs.writeFileSync(coreFile, frag);
const { earnsFantasy, fantasyList, prevFantasy, evalHand, state } = require(coreFile);

let bad = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) bad++;
  console.log((ok ? 'PASS' : 'FAIL') + ' ' + name + (ok ? '' : ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)));
};
const hand = (top, mid, bot) => {
  const ev = evalHand({ top, mid, bot });
  if (!ev.valid) { bad++; console.log('FAIL рука невалидна: ' + JSON.stringify({ top, mid, bot })); }
  return { top, mid, bot };
};

// 1) вход: пара QQ наверху, внизу сет — вход да, удержание нет (расклад Влада из 3-го раунда)
const qqSet = hand(['Qc','Qs','8h'], ['2h','2c','6h','6c','Ac'], ['Kc','Kh','Ks','Td','9c']);
eq('вход QQ (не из фэнтези)', earnsFantasy(qqSet, false), true);
eq('удержание QQ+сет внизу — нельзя', earnsFantasy(qqSet, true), false);

// 2) удержание каре внизу — можно
const quad = hand(['Qc','Qs','8h'], ['9h','9d','9c','4s','2h'], ['Ac','Ad','Ah','As','Kd']);
eq('вход: QQ', earnsFantasy(quad, false), true);
eq('удержание: каре внизу', earnsFantasy(quad, true), true);

// 3) удержание сет наверху — можно
const topSet = hand(['9h','9d','9c'], ['4h','5h','6h','7h','8h'], ['Tc','Jc','Qc','Kc','Ac']);
eq('удержание: сет наверху', earnsFantasy(topSet, true), true);

// 4) слабая рука — не вход и не удержание
const weak = hand(['8h','8d','3d'], ['7h','7d','7c','5c','4h'], ['6h','5h','4d','3h','2d']);
eq('вход: 88 — нет', earnsFantasy(weak, false), false);
eq('вход: 88 (удержание) — нет', earnsFantasy(weak, true), false);

// 5) фол — не заработал фэнтези ни при входе, ни при удержании
const foul = { top: ['Ah','Ad','Ac'], mid: ['2h','3h','4h','5h','7d'], bot: ['8c','9c','Tc','Jc','Qc'] }; // сет наверху сильнее средней — фол
eq('фол: вход нет', earnsFantasy(foul, false), false);
eq('фол: удержание нет', earnsFantasy(foul, true), false);

// 6) fantasyList с учётом prev: игрок 0 в фэнтези был (QQ+ недостаточно), игрок 1 — не был
eq('fantasyList prev=[0]', fantasyList([qqSet, quad], [0]), [1]);
eq('fantasyList prev=[] (вход)', fantasyList([qqSet, quad], []), [0, 1]);
eq('fantasyList без prev — как вход', fantasyList([qqSet]), [0]);

// 7) prevFantasy: предыдущая запись относительно раздачи
state.deals = [{ id: 1, fantasy: [] }, { id: 2, fantasy: [1] }, { id: 3, fantasy: [1, 3] }];
eq('prevFantasy(0) — последняя запись', prevFantasy(0), [1, 3]);
eq('prevFantasy(3) — перед третьей', prevFantasy(3), [1]);
eq('prevFantasy(2) — перед второй', prevFantasy(2), []);
eq('prevFantasy(1) — первая раздача', prevFantasy(1), []);
state.deals = [];
eq('prevFantasy пустой серии', prevFantasy(0), []);

console.log(bad ? ('ПРОВАЛЕНО: ' + bad) : 'Все проверки пройдены');
process.exit(bad ? 1 : 0);
