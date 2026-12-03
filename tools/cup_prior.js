'use strict';
/**
 * 杯赛跨联赛先验：给样本稀少的球队做参数收缩。
 *
 * 思路
 *   杯赛每年换一批队，单队样本常只有 6~13 场，拟合出的攻防参数噪声大。
 *   国内联赛那边有 4 个赛季的数据，参数稳得多，可以当先验。
 *
 * 两个尺度问题
 *   1. 联赛参数是相对「本联赛均值」的，杯赛参数是相对「欧冠均值」的，
 *      不能直接混。做法是用同时出现在两边的球队，算出每个联赛的偏移量。
 *   2. 联赛攻防尺度本身也不同（英超进攻参数普遍比法甲高），偏移量正好吸收这个差异。
 *
 * 收缩
 *   w = n / (n + k)，n 是杯赛场次，k 是收缩强度。
 *   final = w * 杯赛参数 + (1 - w) * (联赛参数 + 联赛偏移)
 *   只在找到联赛先验的队上做，非五大联赛的队保持原样。
 *
 * 用法
 *   node cup_prior.js --model models/cups/ucl.json --csv data/cups/ucl.csv --k 8 --dry
 *   node cup_prior.js --model models/cups/ucl.json --csv data/cups/ucl.csv --k 8
 */

const fs = require('fs');
const path = require('path');
const { loadMatches } = require('./src/data');

const LEAGUES = ['epl', 'laliga', 'seriea', 'bundesliga', 'ligue1'];
const ALIAS = {
  tottenhamhotspur: 'tottenham',
  manchestercity: 'mancity',
  manchesterunited: 'manunited',
  nottinghamforest: 'nottmforest',
  wolverhampton: 'wolves',
  eintrachtfrankfurt: 'einfrankfurt',
  borussiamonchengladbach: 'mgladbach',
  monchengladbach: 'mgladbach',
  cologne: 'koln',
  kolm: 'koln',
  athleticclub: 'athbilbao',
  atleticomadrid: 'athmadrid',
  atletico: 'athmadrid',
  espanyol: 'espanol',
  parissaintgermain: 'parissg',
  newcastle: 'newcastle',
};

function norm(s) {
  return String(s || '').toLowerCase().replace(/[^a-z0-9]/g, '');
}

function parseArgs(argv) {
  const out = { k: 8, dry: false, model: 'models/cups/ucl.json', csv: 'data/cups/ucl.csv' };
  for (let i = 2; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === '--dry') out.dry = true;
    else if (a === '--k') out.k = Number(argv[++i]);
    else if (a === '--model') out.model = argv[++i];
    else if (a === '--csv') out.csv = argv[++i];
  }
  return out;
}

function buildLeagueTables() {
  const tables = {};
  for (const id of LEAGUES) {
    const file = path.join('models', 'leagues', id + '.json');
    if (!fs.existsSync(file)) continue;
    const data = JSON.parse(fs.readFileSync(file, 'utf8'));
    const map = {};
    for (const [name, params] of Object.entries(data.teams || {})) {
      map[norm(name)] = { name, attack: params.attack, defense: params.defense };
    }
    tables[id] = map;
  }
  return tables;
}

function findPrior(team, tables) {
  const key = norm(team);
  const k2 = ALIAS[key] || key;
  for (const [lid, map] of Object.entries(tables)) {
    if (map[k2]) return { league: lid, ref: map[k2] };
  }
  // 再做一次宽松匹配：包含关系
  for (const [lid, map] of Object.entries(tables)) {
    const hit = Object.keys(map).find((n) => n.length >= 5 && (n.includes(k2) || k2.includes(n)));
    if (hit) return { league: lid, ref: map[hit] };
  }
  return null;
}

function means(arr) {
  return arr.reduce((s, x) => s + x, 0) / (arr.length || 1);
}

function shrink(model, teams, tables, k) {
  // 每个联赛的偏移：杯赛均值 - 联赛均值（只用两边都有的队）
  const offsets = {};
  const pairs = [];
  for (const team of Object.keys(model.teams)) {
    const p = findPrior(team, tables);
    if (!p) continue;
    const cup = model.teams[team];
    pairs.push({ lid: p.league, cupA: cup.attack, cupD: cup.defense, lgA: p.ref.attack, lgD: p.ref.defense });
  }
  for (const lid of LEAGUES) {
    const rows = pairs.filter((p) => p.lid === lid);
    if (!rows.length) continue;
    offsets[lid] = {
      attack: means(rows.map((r) => r.cupA - r.lgA)),
      defense: means(rows.map((r) => r.cupD - r.lgD)),
      n: rows.length,
    };
  }

  const result = JSON.parse(JSON.stringify(model.teams));
  const touched = [];
  for (const [team, cup] of Object.entries(model.teams)) {
    const p = findPrior(team, tables);
    if (!p || !offsets[p.league]) continue;
    const off = offsets[p.league];
    const priorA = p.ref.attack + off.attack;
    const priorD = p.ref.defense + off.defense;
    const n = teams.get(team) || 0;
    const w = n / (n + k);
    result[team] = {
      ...cup,
      attack: w * cup.attack + (1 - w) * priorA,
      defense: w * cup.defense + (1 - w) * priorD,
    };
    touched.push({ team, n, w, before: { ...cup }, after: { ...result[team] }, prior: { attack: priorA, defense: priorD }, league: p.league });
  }
  return { teams: result, offsets, touched };
}

function main() {
  const args = parseArgs(process.argv);
  const model = JSON.parse(fs.readFileSync(args.model, 'utf8'));
  const matches = loadMatches(args.csv);
  const counts = new Map();
  for (const m of matches) {
    counts.set(m.home, (counts.get(m.home) || 0) + 1);
    counts.set(m.away, (counts.get(m.away) || 0) + 1);
  }
  const tables = buildLeagueTables();
  const { teams, offsets, touched } = shrink(model, counts, tables, args.k);

  console.log('联赛偏移（杯赛均值 - 联赛均值）:');
  for (const [lid, o] of Object.entries(offsets)) {
    console.log(`  ${lid.padEnd(11)} 攻 ${o.attack >= 0 ? '+' : ''}${o.attack.toFixed(3)}  守 ${o.defense >= 0 ? '+' : ''}${o.defense.toFixed(3)}  参考队 ${o.n} 支`);
  }
  console.log(`\n收缩 ${touched.length} 支队（k=${args.k}）:`);
  for (const t of touched.sort((a, b) => b.n - a.n).slice(0, 8)) {
    console.log(`  ${t.team.padEnd(24)} n=${String(t.n).padStart(2)} w=${t.w.toFixed(2)} 攻 ${t.before.attack.toFixed(3)}→${t.after.attack.toFixed(3)}  守 ${t.before.defense.toFixed(3)}→${t.after.defense.toFixed(3)}`);
  }
  for (const name of ['Arsenal', 'Real Madrid', 'Manchester City']) {
    const t = touched.find((x) => x.team === name);
    if (t) console.log(`  ${name}: 攻 ${t.before.attack.toFixed(3)}→${t.after.attack.toFixed(3)}  守 ${t.before.defense.toFixed(3)}→${t.after.defense.toFixed(3)}（先验 ${t.prior.attack.toFixed(3)}/${t.prior.defense.toFixed(3)}，${t.league}）`);
  }

  if (args.dry) {
    console.log('\n[dry] 未写回模型');
    return;
  }
  const next = { ...model, teams, meta: { ...(model.meta || {}), prior: { source: 'leagues', k: args.k, offsets } } };
  fs.writeFileSync(args.model, JSON.stringify(next, null, 2));
  console.log(`\n已写回 ${args.model}`);
}

if (require.main === module) main();

module.exports = { shrink, buildLeagueTables, findPrior, norm, ALIAS, LEAGUES };
