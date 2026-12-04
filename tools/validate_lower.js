'use strict';
const { loadMatches } = require('./src/data');
const { fitModel } = require('./src/poisson-model');
const { predictMatch } = require('./src/prediction');
const all = loadMatches('data/cups/bra1.csv');
const train = all.filter((m) => m.dateText < '2026-07-01');
const test = all.filter((m) => m.dateText >= '2026-07-01');
const model = fitModel(train, { halfLifeDays: 730, regularization: 0.03, iterations: 900, learningRate: 0.04 });
let ll=0,brier=0,hit=0,n=0,skip=0;
for (const m of test) {
  if (!model.teams[m.home] || !model.teams[m.away]) { skip++; continue; }
  const r = predictMatch(model, m.home, m.away, {}); const p = r.probabilities;
  if (!p) { skip++; continue; }
  const a = m.homeGoals > m.awayGoals ? 'home' : (m.homeGoals < m.awayGoals ? 'away' : 'draw');
  ll += -Math.log(Math.min(Math.max(p[a],1e-6),1-1e-6));
  for (const k of ['home','draw','away']) brier += (p[k]-(k===a?1:0))**2;
  if (p[a]===Math.max(p.home,p.draw,p.away)) hit++;
  n++;
}
console.log(`巴西甲 训练${train.length}场 检验${test.length}场 | LogLoss=${(ll/n).toFixed(4)} Brier=${(brier/(3*n)).toFixed(4)} acc=${(hit/n*100).toFixed(1)}% n=${n} skip=${skip}`);
const home=all.filter(m=>m.homeGoals>m.awayGoals).length, draw=all.filter(m=>m.homeGoals===m.awayGoals).length;
const aw=all.length-home-draw;
console.log(`全样本 主${(home/all.length*100).toFixed(1)}% 平${(draw/all.length*100).toFixed(1)}% 客${(aw/all.length*100).toFixed(1)}% 场均进球${(all.reduce((s,m)=>s+m.homeGoals+m.awayGoals,0)/all.length).toFixed(2)}`);
