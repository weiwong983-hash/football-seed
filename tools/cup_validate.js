'use strict';
/**
 * 验证跨联赛先验对杯赛模型的增益。
 * 训练集固定为 2024-25，检验集为 2025-26，逐组对比收缩强度 k。
 */

const { loadMatches } = require('./src/data');
const { fitModel } = require('./src/poisson-model');
const { predictMatch } = require('./src/prediction');
const { shrink, buildLeagueTables } = require('./cup_prior');

const all = loadMatches('data/cups/ucl.csv');
const train = all.filter((m) => m.dateText >= '2024-07-01' && m.dateText < '2025-07-01');
const test = all.filter((m) => m.dateText >= '2025-07-01');
const counts = new Map();
for (const m of train) {
  counts.set(m.home, (counts.get(m.home) || 0) + 1);
  counts.set(m.away, (counts.get(m.away) || 0) + 1);
}
const tables = buildLeagueTables();
const base = fitModel(train, { halfLifeDays: 730, regularization: 0.03, iterations: 900, learningRate: 0.04 });

function evaluate(model, matches) {
  let ll = 0, brier = 0, hit = 0, n = 0, skipped = 0;
  for (const m of matches) {
    if (!model.teams[m.home] || !model.teams[m.away]) { skipped++; continue; }
    const r = predictMatch(model, m.home, m.away, {});
    const p = r.probabilities;
    if (!p) { skipped++; continue; }
    const actual = m.homeGoals > m.awayGoals ? 'home' : (m.homeGoals < m.awayGoals ? 'away' : 'draw');
    ll += -Math.log(Math.min(Math.max(p[actual], 1e-6), 1 - 1e-6));
    for (const k of ['home', 'draw', 'away']) brier += (p[k] - (k === actual ? 1 : 0)) ** 2;
    if (p[actual] === Math.max(p.home, p.draw, p.away)) hit++;
    n++;
  }
  return { ll: ll / n, brier: brier / (3 * n), acc: hit / n, n, skipped };
}

const e0 = evaluate(base, test);
console.log(`训练 ${train.length} 场｜检验 ${test.length} 场｜不收缩：LogLoss=${e0.ll.toFixed(4)} Brier=${e0.brier.toFixed(4)} acc=${(e0.acc * 100).toFixed(1)}% n=${e0.n} skip=${e0.skipped}`);
for (const k of [4, 8, 12, 20, 30]) {
  const { teams } = shrink(base, counts, tables, k);
  const e = evaluate({ ...base, teams }, test);
  const delta = e.ll - e0.ll;
  console.log(`k=${String(k).padStart(2)}   LogLoss=${e.ll.toFixed(4)} (${delta >= 0 ? '+' : ''}${delta.toFixed(4)})  Brier=${e.brier.toFixed(4)}  acc=${(e.acc * 100).toFixed(1)}%  n=${e.n}`);
}
