// Турнирные таблицы (index.html): год и месяц по дате НАЧАЛА серии.
// Запуск: node tests/test_tournament.js
// Правило: серия, начатая 31 декабря и закрытая 1 января в 1:30, идёт в прошлый год;
// новый год и новый месяц начинаются с нуля. Зачёт — сумма очков (OFC + Ананас вместе).
const fs = require('fs');
const path = require('path');
const os = require('os');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const src = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const i1 = src.indexOf('const MONTH_NAMES');
const i2 = src.indexOf('/* ── статистика распознавания');
if (i1 < 0 || i2 < 0 || i2 < i1) { console.log('FAIL не найден блок турнирных таблиц'); process.exit(1); }
const frag = 'const COLORS = ["c0","c1","c2","c3","c4","c5","c6","c7"];\n' +
  'function escapeHtml(s){ return String(s).replace(/[&<>"\']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","\'":"&#39;"}[c])); }\n' +
  'const MEDALS = ["🥇", "🥈", "🥉", "4", "5", "6", "7", "8"];\n' +
  'const medalFor = place => (place >= 1 && place <= 3) ? MEDALS[place - 1] : (place || "—");\n' +
  src.slice(i1, i2) +
  '\nmodule.exports = { seriesPeriod, tourAgg, tourTableHtml, tourWinnerHtml, tournamentHtml, MONTH_NAMES };';
const coreFile = path.join(os.tmpdir(), 'ofc_tournament_core.js');
fs.writeFileSync(coreFile, frag);
const T = require(coreFile);

let bad = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) bad++;
  console.log((ok ? 'PASS' : 'FAIL') + ' ' + name + (ok ? '' : ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)));
};
const ok = (name, cond) => { if (!cond) bad++; console.log((cond ? 'PASS' : 'FAIL') + ' ' + name); };
const dt = (y, m, d, h, mi) => new Date(y, m - 1, d, h, mi).getTime();
const nm = i => ['Сергей', 'Влад', 'Ира', 'Мила'][i] || ('Игрок ' + (i + 1));

const Y = new Date().getFullYear();

// ── seriesPeriod: период по началу серии
const night = {id: 1, startedAt: dt(Y - 1, 12, 31, 23, 20), endedAt: dt(Y, 1, 1, 1, 30), deals: [{ts: dt(Y, 1, 1, 1, 30)}]};
eq('P1 серия 31.12 23:20 → 1.01 01:30 — это (Y-1), декабрь', T.seriesPeriod(night), {year: Y - 1, month: 11});
eq('P2 без startedAt — по первой раздаче', T.seriesPeriod({deals: [{ts: dt(Y, 1, 5, 20, 0)}], endedAt: dt(Y, 1, 6, 0, 0)}), {year: Y, month: 0});
eq('P3 без startedAt и раздач — по endedAt', T.seriesPeriod({endedAt: dt(Y, 3, 4, 12, 0)}), {year: Y, month: 2});
eq('P4 без дат — null', T.seriesPeriod({id: 5}), null);

// ── tourAgg: сумма очков, серии, победы, лучшая серия, участники
const mk = (startedAt, totals, wins, roster) => ({
  id: startedAt, startedAt, endedAt: startedAt + 3600000, rounds: 4,
  names: ['Сергей', 'Влад', 'Ира', 'Мила'],
  totals, roster: roster || [0, 1, 2, 3],
  players: totals.map((_, i) => ({rounds: 4, royal: 0, fouls: 0, best: 10, wins: wins[i] || 0})),
});
const dec = [mk(dt(Y - 1, 12, 31, 23, 20), [40, -10, 5, -35], [1, 0, 0, 0]),
             mk(dt(Y - 1, 12, 20, 20, 0), [15, -5, 20, -30], [0, 0, 1, 0])];
const aDec = T.tourAgg(dec, 4);
eq('A1 декабрь: очки Сергея 40+15=55', aDec[0].total, 55);
eq('A2 декабрь: серий 2, раундов 8, побед 1, лучшая серия +40', [aDec[0].series, aDec[0].rounds, aDec[0].wins, aDec[0].bs], [2, 8, 1, 40]);
eq('A3 у Иры лучшая серия +20, побед 1', [aDec[2].total, aDec[2].wins, aDec[2].bs], [25, 1, 20]);
const aPin = T.tourAgg([mk(dt(Y, 1, 2, 20, 0), [10, 20, 0, -30], [0, 1, 0, 0], [0, 1])], 4);
eq('A4 Ананас: в таблице только участники 0 и 1', aPin.map(a => a.i), [0, 1]);
eq('A5 Ананас: очки участников', aPin.map(a => a.total), [10, 20]);

// ── таблица и победители: зачёт — победы в сериях, при равенстве — очки
const tbl = T.tourTableHtml(aDec, nm);
ok('T1 в таблице Сергей и медаль', tbl.includes('Сергей') && tbl.includes('🥇'));
ok('T2 в таблице есть очки +55 и победы', tbl.includes('+55') && tbl.includes('Победы в сериях'));
ok('T3 порядок строк — по победам, затем по очкам: Сергей (1 победа, +55) выше Иры (1 победа, +25), Ира выше Влада (0 побед)',
  tbl.indexOf('Сергей') < tbl.indexOf('Ира') && tbl.indexOf('Ира') < tbl.indexOf('Влад'));
const wDec = T.tourWinnerHtml(aDec, nm);
ok('W1 победитель декабря — Сергей (1 победа, +55 очков)', wDec.includes('Сергей') && wDec.includes('побед: 1') && wDec.includes('+55 очков'));
const aTie = T.tourAgg([mk(dt(Y - 1, 12, 1, 20, 0), [30, -5, 5, -30], [0, 0, 0, 0]),
                         mk(dt(Y - 1, 12, 2, 20, 0), [-10, 25, 15, -30], [0, 0, 0, 0])], 4);
// побед нет ни у кого, очки по 20 у троих — ничья по очкам
const wTie = T.tourWinnerHtml(aTie, nm);
ok('W2 ничья по очкам при равных победах — три победителя', (wTie.match(/🥇/g) || []).length === 3);
const tieTbl = T.tourTableHtml(aTie, nm);
ok('W3 при полном равенстве места делятся (три 🥇)', (tieTbl.match(/class="place">🥇/g) || []).length === 3);
// победы важнее очков: у Сергея больше очков, у Милы больше побед
const aWins = T.tourAgg([mk(dt(Y - 1, 12, 1, 20, 0), [100, 10, -50, -60], [0, 0, 0, 2])], 4);
const wWins = T.tourWinnerHtml(aWins, nm);
ok('W4 победитель по победам, а не по очкам — Мила', wWins.includes('Мила') && !wWins.includes('Сергей'));
const winsTbl = T.tourTableHtml(aWins, nm);
ok('W5 Мила на первом месте несмотря на меньше очков', winsTbl.indexOf('Мила') < winsTbl.indexOf('Сергей'));
// равенство побед решает тай-брейк по очкам
const aTb = T.tourAgg([mk(dt(Y - 1, 12, 1, 20, 0), [10, 60, -30, -40], [1, 1, 0, 0])], 4);
ok('W6 равные победы — выше по очкам (Влад)', T.tourWinnerHtml(aTb, nm).includes('Влад') && !T.tourWinnerHtml(aTb, nm).includes('Сергей'));

// ── tournamentHtml: раскладка по годам и месяцам, новый год с нуля
const series = dec.concat([
  mk(dt(Y, 1, 1, 2, 0), [-50, 30, 20, 0], [0, 1, 0, 0]),    // январь Y — новая серия
]);
const all = T.tournamentHtml(series, 4, nm);
ok('H1 есть прошлый год и текущий год', all.includes('Год ' + (Y - 1)) && all.includes('Год ' + Y));
ok('H2 есть December прошлого года и январь текущего', all.includes('Декабрь ' + (Y - 1)) && all.includes('Январь ' + Y));
const secLast = T.tourAgg(dec, 4).find(a => a.i === 1).total;   // Влад в декабре -15
const secNew = T.tourAgg([series[2]], 4).find(a => a.i === 1).total;  // Влад в январе +30
eq('H3 счёт прошлого года не смешивается с новым', secLast, -15);
eq('H4 новый год считается с нуля (Влад +30, а не +15)', secNew, 30);
ok('H5 победитель прошлого года — Сергей (1 победа, тай-брейк +55 очков)', all.includes('Год ' + (Y - 1) + ' · 🥇 <b style="color:c0">Сергей</b> <b>побед: 1</b> <span style="color:var(--dim)">(+55 очков)</span>'));
ok('H6 победитель января — Влад (1 победа, +30 очков)', all.includes('Январь ' + Y + ' · 🥇 <b style="color:c1">Влад</b> <b>побед: 1</b> <span style="color:var(--dim)">(+30 очков)</span>'));
ok('H7 пояснение про серию с 31 декабря на 1 января есть', all.includes('начатая 31 декабря'));

// ── текущая (незакрытая) серия id='cur' тоже в счёте своего месяца
// (ничья 0.5/0.5: у Влада в январе 1 + 0.5 = 1.5 побед и +40 очков, у Сергея 0.5 побед)
const cur = Object.assign(mk(dt(Y, 1, 3, 21, 0), [10, 10, -10, -10], [0.5, 0.5, 0, 0]), {id: 'cur'});
const allCur = T.tournamentHtml(series.concat([cur]), 4, nm);
ok('H8 текущая серия учтена в январе (Влад 1.5 побед, +40 очков)', allCur.includes('Январь ' + Y + ' · 🥇 <b style="color:c1">Влад</b> <b>побед: 1.5</b> <span style="color:var(--dim)">(+40 очков)</span>'));

// ── пустой текущий месяц показывается строкой «серий пока нет»
const allEmpty = T.tournamentHtml(dec, 4, nm);
ok('H9 у пустого периода — «серий пока нет, счёт с нуля»', /— серий пока нет, счёт с нуля\./.test(allEmpty));

console.log(bad ? ('ПРОВАЛЕНО: ' + bad) : 'ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ');
process.exit(bad ? 1 : 0);
