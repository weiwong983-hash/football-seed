#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
足球预测 · 伤停日更（云主机版，纯标准库，无第三方依赖）

抓 samsports 伤停总页 → 按球队归属切成五大联赛 → LLM 抽取球员可用性
→ 按规则表算攻/守乘数 → 写 lineup_seed.json → 推 GitHub

用法:
  python3 refresh.py          # 抓取 + 抽取 + 推送
  python3 refresh.py --dry    # 只抓取和抽取，不推送
"""

import base64
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(HERE, ".env")
STATE_FILE = os.path.join(HERE, "last_version.json")
OUT_FILE = os.path.join(HERE, "lineup_seed.json")
LOG_FILE = os.path.join(HERE, "refresh.log")

SRC = "https://www.samsports.io/football/injuries"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
CST = timezone(timedelta(hours=8))

GITHUB_REPO = "weiwong983-hash/football-seed"
GITHUB_PATH = "lineup_seed.json"
GITHUB_BRANCH = "main"

LEAGUES = [
    ("epl", "英超", [
        "Arsenal", "Aston Villa", "Bournemouth", "Brentford", "Brighton",
        "Burnley", "Chelsea", "Crystal Palace", "Everton", "Fulham",
        "Leeds United", "Liverpool", "Manchester City", "Manchester United",
        "Newcastle United", "Nottingham Forest", "Sunderland",
        "Tottenham Hotspur", "West Ham United", "Wolverhampton",
    ]),
    ("laliga", "西甲", [
        "Alaves", "Athletic Club", "Atletico Madrid", "Barcelona", "Celta Vigo",
        "Elche", "Espanyol", "Getafe", "Girona", "Levante", "Mallorca",
        "Osasuna", "Rayo Vallecano", "Real Betis", "Real Madrid", "Real Oviedo",
        "Real Sociedad", "Sevilla", "Valencia", "Villarreal",
    ]),
    ("seriea", "意甲", [
        "AC Milan", "Atalanta", "Bologna", "Cagliari", "Como", "Cremonese",
        "Fiorentina", "Genoa", "Hellas Verona", "Inter", "Juventus", "Lazio",
        "Lecce", "Napoli", "Parma", "Pisa", "Roma", "Sassuolo", "Torino", "Udinese",
    ]),
    ("bundesliga", "德甲", [
        "Augsburg", "Bayer Leverkusen", "Bayern Munich", "Borussia Dortmund",
        "Borussia Monchengladbach", "Eintracht Frankfurt", "Freiburg",
        "Hamburger SV", "Heidenheim", "Hoffenheim", "Mainz", "RB Leipzig",
        "St. Pauli", "Stuttgart", "Union Berlin", "Werder Bremen", "Wolfsburg",
        "FC Cologne",
    ]),
    ("ligue1", "法甲", [
        "Angers", "Auxerre", "Brest", "Le Havre", "Lens", "Lille", "Lorient",
        "Lyon", "Marseille", "Metz", "Monaco", "Nantes", "Nice", "Paris FC",
        "Paris Saint-Germain", "Rennes", "Strasbourg", "Toulouse",
    ]),
]

# 与 Windows 版 availability-agent.js / availability.js 完全一致的规则
IMPACT_MATRIX = {
    "FWD": {"star": (-0.09, 0.01), "starter": (-0.06, 0.0), "rotation": (-0.03, 0.0)},
    "MID": {"star": (-0.08, 0.02), "starter": (-0.05, 0.01), "rotation": (-0.02, 0.0)},
    "DEF": {"star": (-0.02, 0.06), "starter": (-0.01, 0.04), "rotation": (0.0, 0.02)},
    "GK":  {"star": (0.0, 0.06), "starter": (0.0, 0.04), "rotation": (0.0, 0.02)},
}
STATUS_WEIGHTS = {"out": 1.0, "suspended": 1.0, "doubtful": 0.5, "returning": 0.0, "available": 0.0}
ATTACK_FLOOR, ATTACK_CEIL = -0.35, 0.25
DEFENCE_FLOOR, DEFENCE_CEIL = -0.2, 0.4

STATUS_CN = {"out": "伤缺", "suspended": "停赛", "doubtful": "存疑",
             "returning": "复出", "available": "可用"}

GENERIC = {
    "fc", "afc", "cf", "tsg", "vfb", "vfl", "fsv", "rb", "losc", "olympique",
    "deportivo", "ac", "as", "ss", "ssc", "us", "sc", "sv", "sd", "ca", "club",
    "de", "del", "di",
}
ALIAS = {"bayernmunchen": "bayernmunich", "koln": "cologne"}

ENTITIES = [
    ("&amp;", "&"), ("&#039;", "'"), ("&#39;", "'"), ("&quot;", '"'),
    ("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"), ("&#8217;", "'"), ("&eacute;", "é"),
]

SYS_PROMPT = """你是足球伤停情报的结构化抽取器。

输入若干行，每行格式：球员名 | 球队 | 位置码 | 伤情 | 缺阵时长 | 预计回归

只输出 JSON，格式：
{"entries":[{"team":"","player":"","status":"","position":"","importance":""}]}

规则：
1. 只抽取输入里出现的球员，绝不虚构，不要输出输入之外的任何球队或球员。
2. team 必须原样照抄输入中的球队名，不要翻译、不要改写、不要加后缀。
3. status 只能是 out / suspended / returning / available：
   - 停赛（Red Card / Suspension / 停赛）→ suspended
   - 伤缺 → out
4. position 按位置码转换：GK→GK；CB/LB/RB/LWB/RWB/SW→DEF；CM/CDM/CAM/RM/LM/DM/AM→MID；ST/CF/SS/RW/LW→FWD；无法判断填 MID。
5. importance 只能是 star / starter / rotation：队内头号球星或绝对核心填 star；常规首发填 starter；替补或轮换填 rotation。
6. 不要输出任何影响数值、概率或胜负判断。"""


def log(msg):
    line = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S") + "  " + msg
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_env():
    conf = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                conf[key.strip()] = value.strip()
    for key in ("GITHUB_TOKEN", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        if os.environ.get(key):
            conf.setdefault(key, os.environ[key])
    conf.setdefault("LLM_BASE_URL", "https://api.deepseek.com")
    conf.setdefault("LLM_MODEL", "deepseek-chat")
    return conf


def http_get(url, timeout=60):
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def http_json_post(url, payload, headers, timeout=150):
    data = json.dumps(payload).encode("utf-8")
    req = Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": UA,
        **headers,
    })
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def norm(raw):
    s = raw.lower()
    for src_char, dst_char in (("ø", "o"), ("ł", "l"), ("ß", "ss"), ("đ", "d"), ("ı", "i")):
        s = s.replace(src_char, dst_char)
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("&", " ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    words = [w for w in s.split() if w not in GENERIC and not w.isdigit()]
    key = "".join(words)
    return ALIAS.get(key, key)


TEAM_INDEX = {}
LEAGUE_TEAMS = {}
for league_id, league_name, teams in LEAGUES:
    LEAGUE_TEAMS[league_id] = teams
    for team in teams:
        key = norm(team)
        if key and key not in TEAM_INDEX:
            TEAM_INDEX[key] = (league_id, team)


def resolve_team(raw):
    key = norm(raw)
    if not key:
        return None
    if key in TEAM_INDEX:
        return TEAM_INDEX[key]
    best = None
    for cand in TEAM_INDEX:
        if len(cand) < 4 or len(key) < 4:
            continue
        if cand in key or key in cand:
            if best is None or len(cand) > len(best):
                best = cand
    return TEAM_INDEX[best] if best else None


def unescape_all(text):
    for src, dst in ENTITIES:
        text = text.replace(src, dst)
    return text


def to_lines(html):
    html = re.sub(r"(?is)<script.*?</script>", "", html)
    html = re.sub(r"(?is)<style.*?</style>", "", html)
    html = re.sub(r"<[^>]+>", "\n", html)
    lines = [unescape_all(x).strip() for x in html.split("\n")]
    return [x for x in lines if x]


def parse_rows(lines):
    rows = []
    for i, line in enumerate(lines):
        m = re.match(r"^(.{2,60}?)\s*·\s*([A-Z0-9/+]{2,4})$", line)
        if not m:
            continue
        team_raw = m.group(1).strip()
        pos = m.group(2).strip()
        player = lines[i - 1].strip() if i > 0 else ""
        injury, out_line, due_back = "", "", ""
        for item in lines[i + 1:i + 4]:
            if re.match(r"(?i)^due back", item):
                due_back = due_back or item
            elif re.match(r"(?i)^out\b", item):
                out_line = out_line or item
            elif not injury:
                injury = item
        rows.append({"player": player, "team_raw": team_raw, "pos": pos,
                     "injury": injury, "out": out_line, "due": due_back})
    return rows


def llm_extract(league_name, text, conf):
    payload = {
        "model": conf.get("LLM_MODEL", "deepseek-chat"),
        "messages": [
            {"role": "system", "content": SYS_PROMPT},
            {"role": "user", "content": "联赛：%s\n\n%s" % (league_name, text)},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    base = conf.get("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")
    result = http_json_post(base + "/chat/completions", payload,
                            {"Authorization": "Bearer " + conf.get("LLM_API_KEY", "")})
    content = result["choices"][0]["message"]["content"].strip()
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    return json.loads(content).get("entries", [])


def build_items(team_players):
    items = []
    for team in sorted(team_players):
        attack, defence, notes = 0.0, 0.0, []
        for entry in team_players[team]:
            weight = STATUS_WEIGHTS.get(entry["status"], 0.0)
            if weight <= 0:
                continue
            pos = entry["position"] if entry["position"] in IMPACT_MATRIX else "MID"
            level = entry["importance"] if entry["importance"] in IMPACT_MATRIX[pos] else "starter"
            a_imp, d_imp = IMPACT_MATRIX[pos][level]
            attack += a_imp * weight
            defence += d_imp * weight
            notes.append("%s %s" % (entry["player"], STATUS_CN.get(entry["status"], entry["status"])))
        attack = max(ATTACK_FLOOR, min(ATTACK_CEIL, attack))
        defence = max(DEFENCE_FLOOR, min(DEFENCE_CEIL, defence))
        if abs(attack) < 0.005 and abs(defence) < 0.005:
            continue
        items.append({
            "team": team,
            "attack": round(1 + attack, 3),
            "defence": round(1 + defence, 3),
            "note": ("伤停：" + "；".join(notes[:6])) if notes else "",
        })
    return items


LEAGUE_OF = {}
for _lid, _lname, _tlist in LEAGUES:
    for _t in _tlist:
        LEAGUE_OF[_t] = _lid

AVAIL_FILE = "/home/user/football-predictor/data/availability.json"


IMP_CACHE_FILE = "/home/user/football-seed/importance_cache.json"


def _pkey(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def load_imp_cache():
    try:
        with open(IMP_CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def save_imp_cache(cache):
    try:
        with open(IMP_CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=1, sort_keys=True)
            fh.write("\n")
    except Exception as exc:  # noqa: BLE001
        log("写重要度缓存失败: %s" % exc)


def apply_imp_cache(team_players, cache):
    """同一球员首次判定后固定 position/importance，之后只更新状态，避免每日重判导致概率抖动。"""
    locked = 0
    for team, entries in team_players.items():
        for entry in entries:
            key = team + "|" + _pkey(entry["player"])
            cached = cache.get(key)
            if cached:
                if (entry["position"] != cached.get("position")
                        or entry["importance"] != cached.get("importance")):
                    locked += 1
                entry["position"] = cached.get("position", entry["position"])
                entry["importance"] = cached.get("importance", entry["importance"])
            else:
                cache[key] = {
                    "position": entry["position"],
                    "importance": entry["importance"],
                    "team": team,
                    "player": entry["player"],
                    "first": datetime.now(CST).strftime("%Y-%m-%d"),
                }
    return locked


def build_availability(team_players):
    """给本地预测项目写 availability.json：球员级满值影响，status 折算交给 node 侧处理。"""
    comps = {}
    for team in sorted(team_players):
        lid = LEAGUE_OF.get(team)
        if not lid:
            continue
        players = []
        for idx, entry in enumerate(team_players[team]):
            pos = entry["position"] if entry["position"] in IMPACT_MATRIX else "MID"
            level = entry["importance"] if entry["importance"] in IMPACT_MATRIX[pos] else "starter"
            a_imp, d_imp = IMPACT_MATRIX[pos][level]
            players.append({
                "name": entry["player"],
                "status": entry["status"],
                "attackImpact": a_imp,
                "defenseImpact": d_imp,
                "note": "%s/%s" % (pos, level),
                "order": idx,
            })
        if players:
            comps.setdefault(lid, {})[team] = {"players": players}
    return {
        "version": 1,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "000Z",
        "source": "cloud:daily-refresh",
        "competitions": comps,
    }


def next_version():
    base = int(datetime.now(CST).strftime("%Y%m%d")) * 100
    prev = 0
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            prev = int(json.load(fh).get("version", 0))
    except (OSError, ValueError, json.JSONDecodeError):
        prev = 0
    if base < prev < base + 99:
        return prev + 1
    return base + 1


def fetch_remote_version(token):
    api = "https://api.github.com/repos/%s/contents/%s" % (GITHUB_REPO, GITHUB_PATH)
    req = Request(api + "?ref=" + GITHUB_BRANCH,
                  headers={"User-Agent": UA, "Accept": "application/vnd.github+json",
                           "Authorization": "token " + token})
    try:
        with urlopen(req, timeout=40) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        raw = base64.b64decode(payload.get("content", "")).decode("utf-8")
        return int(json.loads(raw).get("version", 0))
    except Exception:  # noqa: BLE001
        return 0


def push_github(seed_path, version, token):
    api = "https://api.github.com/repos/%s/contents/%s" % (GITHUB_REPO, GITHUB_PATH)
    headers = {"Authorization": "token " + token, "Accept": "application/vnd.github+json"}
    sha = None
    req = Request(api + "?ref=" + GITHUB_BRANCH, headers={"User-Agent": UA, **headers})
    try:
        with urlopen(req, timeout=40) as resp:
            sha = json.loads(resp.read().decode("utf-8")).get("sha")
    except HTTPError as err:
        if err.code != 404:
            raise
    with open(seed_path, "rb") as fh:
        content_b64 = base64.b64encode(fh.read()).decode("ascii")
    body = {"message": "seed v%d" % version, "content": content_b64, "branch": GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    req = Request(api, data=json.dumps(body).encode("utf-8"), method="PUT",
                  headers={"Content-Type": "application/json", "User-Agent": UA, **headers})
    with urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    return result.get("content", {}).get("sha", "")[:7]


def check_token_expiry(token, warn_days=14):
    """看一眼 token 还能用多久；快到期或已失效就写进日志，避免到期当天才发现推送失败。"""
    if not token:
        log("[预警] 没有 GITHUB_TOKEN，推送会失败")
        return
    req = Request("https://api.github.com/user",
                  headers={"Authorization": "token " + token, "User-Agent": UA})
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.headers.get("github-authentication-token-expiration") or ""
    except HTTPError as exc:
        if exc.code == 401:
            log("[预警] GITHUB_TOKEN 已失效（401），今晚推送会失败，请尽快更换")
        else:
            log("[预警] token 检查失败：HTTP %s" % exc.code)
        return
    except Exception as exc:  # noqa: BLE001
        log("[预警] token 检查异常：%s" % exc)
        return
    if not raw:
        log("token 无到期日，长期有效")
        return
    try:
        exp = datetime.strptime(raw.replace("UTC", "").strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        log("token 到期日解析不了：%s" % raw)
        return
    exp = exp.replace(tzinfo=timezone.utc)
    left = (exp - datetime.now(timezone.utc)).days
    when = exp.astimezone(CST).strftime("%Y-%m-%d %H:%M")
    if left < 0:
        log("[预警] GITHUB_TOKEN 已于 %s（北京时间）过期，推送会失败" % when)
    elif left <= warn_days:
        log("[预警] GITHUB_TOKEN 将在 %s（北京时间）过期，还剩 %d 天，请提前更换" % (when, left))
    else:
        log("token 有效期至 %s（北京时间），还剩 %d 天" % (when, left))


def main():
    dry = "--dry" in sys.argv
    conf = load_env()

    log("=== 开始 ===")
    check_token_expiry(conf.get("GITHUB_TOKEN", ""))
    html = http_get(SRC)
    rows = parse_rows(to_lines(html))
    log("抓取行数: %d" % len(rows))

    buckets = {lid: [] for lid, _, _ in LEAGUES}
    dropped = set()
    for row in rows:
        hit = resolve_team(row["team_raw"])
        if not hit:
            dropped.add(row["team_raw"])
            continue
        buckets[hit[0]].append({**row, "team": hit[1]})

    team_players = {}
    for league_id, league_name, _teams in LEAGUES:
        rows_lg = buckets[league_id]
        if not rows_lg:
            log("[%s] 无数据，跳过" % league_name)
            continue
        text = "\n".join(
            " | ".join(x for x in [r["player"], r["team"], r["pos"], r["injury"], r["out"], r["due"]] if x)
            for r in rows_lg
        )
        try:
            entries = llm_extract(league_name, text, conf)
        except Exception as exc:  # noqa: BLE001
            log("[%s] 抽取失败: %s" % (league_name, exc))
            continue

        kept = []
        for entry in entries:
            team_raw = str(entry.get("team", "")).strip()
            player = str(entry.get("player", "")).strip()
            if not team_raw or not player:
                continue
            hit = resolve_team(team_raw)
            if not hit or hit[0] != league_id:
                continue
            status = str(entry.get("status", "out")).strip().lower()
            kept.append({
                "team": hit[1],
                "player": player,
                "status": status if status in STATUS_WEIGHTS else "out",
                "position": str(entry.get("position", "MID")).strip().upper(),
                "importance": str(entry.get("importance", "starter")).strip().lower(),
            })
        for entry in kept:
            team_players.setdefault(entry["team"], []).append(entry)
        log("[%s] 清单 %d 行 → 抽取 %d 条 → 采用 %d 条" % (league_name, len(rows_lg), len(entries), len(kept)))

    log("丢弃非五大联赛球队: %d 队" % len(dropped))
    cache = load_imp_cache()
    locked = apply_imp_cache(team_players, cache)
    save_imp_cache(cache)
    log("重要度缓存：锁定 %d 处差异，共 %d 名球员" % (locked, len(cache)))
    items = build_items(team_players)
    if len(items) < 10:
        log("受影响球队仅 %d 个，疑似异常，终止不推送" % len(items))
        return 1

    version = next_version()
    token = conf.get("GITHUB_TOKEN", "")
    if not dry and token:
        version = max(version, fetch_remote_version(token) + 1)
    if version % 100 > 99:
        version -= 100
    per_comp = {}
    for lid, _lname, tlist in LEAGUES:
        per_comp[lid] = sum(1 for it in items if it["team"] in tlist)
    seed = {
        "version": version,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "000Z",
        "source": "cloud:daily-refresh",
        "note": "全量快照：本文件列出的队就是当前有伤停影响的全部；没列出的队视为无影响",
        "items": items,
        "meta": {"competitions": per_comp, "competitionsIncluded": [lid for lid, _, _ in LEAGUES]},
    }
    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        json.dump(seed, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    log("已写出 version=%d 受影响队=%d 联赛分布=%s" % (version, len(items), per_comp))

    avail = build_availability(team_players)
    try:
        os.makedirs(os.path.dirname(AVAIL_FILE), exist_ok=True)
        with open(AVAIL_FILE, "w", encoding="utf-8") as fh:
            json.dump(avail, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        n_team = sum(len(v) for v in avail["competitions"].values())
        n_player = sum(len(t["players"]) for v in avail["competitions"].values() for t in v.values())
        log("已同步 availability.json：%d 队 / %d 名球员 → %s" % (n_team, n_player, AVAIL_FILE))
    except Exception as exc:  # noqa: BLE001
        log("同步 availability.json 失败：%s" % exc)

    if dry:
        log("--dry 模式，不推送")
        return 0

    if not token:
        log("缺少 GITHUB_TOKEN，无法推送")
        return 1
    sha = push_github(OUT_FILE, version, token)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump({"version": version, "at": datetime.now(CST).isoformat()}, fh)
    log("已推送 version=%d 队数=%d sha=%s" % (version, len(items), sha))
    log("=== 结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
