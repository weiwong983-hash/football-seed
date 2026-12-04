#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
赛前简报（云主机版，纯标准库）

流程：ESPN 公开赛程 → 只留五大联赛对阵 → 逐场跑模型（node cli predict --json）
     → LLM 把结构化结论润色成中文简报 → 写 briefs/*.md → 推 GitHub

用法:
  python3 football-brief.py             # 默认取未来 36 小时内的比赛
  python3 football-brief.py --dry        # 只生成，不推送
  python3 football-brief.py --date 20261205   # 指定 UTC 日期（手动补跑）
"""

import base64
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = "/home/user/football-predictor"
ENV_FILE = "/home/user/football-seed/.env"
BRIEF_DIR = os.path.join(ROOT, "data", "briefs")
LOG_FILE = os.path.join(ROOT, "data", "brief.log")

CST = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

GITHUB_REPO = "weiwong983-hash/football-seed"
GITHUB_BRANCH = "main"

# league_id, 中文名, ESPN 路径, 队名清单
LEAGUES = [
    ("epl", "英超", "eng.1", [
        "Arsenal", "Aston Villa", "Bournemouth", "Brentford", "Brighton",
        "Burnley", "Chelsea", "Crystal Palace", "Everton", "Fulham",
        "Leeds United", "Liverpool", "Manchester City", "Manchester United",
        "Newcastle United", "Nottingham Forest", "Sunderland",
        "Tottenham Hotspur", "West Ham United", "Wolverhampton",
    ]),
    ("laliga", "西甲", "esp.1", [
        "Alaves", "Athletic Club", "Atletico Madrid", "Barcelona", "Celta Vigo",
        "Elche", "Espanyol", "Getafe", "Girona", "Levante", "Mallorca",
        "Osasuna", "Rayo Vallecano", "Real Betis", "Real Madrid", "Real Oviedo",
        "Real Sociedad", "Sevilla", "Valencia", "Villarreal",
    ]),
    ("seriea", "意甲", "ita.1", [
        "AC Milan", "Atalanta", "Bologna", "Cagliari", "Como", "Cremonese",
        "Fiorentina", "Genoa", "Hellas Verona", "Inter", "Juventus", "Lazio",
        "Lecce", "Napoli", "Parma", "Pisa", "Roma", "Sassuolo", "Torino", "Udinese",
    ]),
    ("bundesliga", "德甲", "ger.1", [
        "Augsburg", "Bayer Leverkusen", "Bayern Munich", "Borussia Dortmund",
        "Borussia Monchengladbach", "Eintracht Frankfurt", "Freiburg",
        "Hamburger SV", "Heidenheim", "Hoffenheim", "Mainz", "RB Leipzig",
        "St. Pauli", "Stuttgart", "Union Berlin", "Werder Bremen", "Wolfsburg",
        "FC Cologne",
    ]),
    ("ligue1", "法甲", "fra.1", [
        "Angers", "Auxerre", "Brest", "Le Havre", "Lens", "Lille", "Lorient",
        "Lyon", "Marseille", "Metz", "Monaco", "Nantes", "Nice", "Paris FC",
        "Paris Saint-Germain", "Rennes", "Strasbourg", "Toulouse",
    ]),
]

GENERIC = {
    "fc", "afc", "cf", "tsg", "vfb", "vfl", "fsv", "rb", "losc", "olympique",
    "deportivo", "ac", "as", "ss", "ssc", "us", "sc", "sv", "sd", "ca", "club",
    "de", "del", "di",
}
ALIAS = {
    "tottenhamhotspur": "tottenham",
    "manchestercity": "mancity",
    "manchesterunited": "manunited",
    "nottinghamforest": "nottmforest",
    "wolverhampton": "wolves",
    "eintrachtfrankfurt": "einfrankfurt",
    "borussiamonchengladbach": "mgladbach",
    "monchengladbach": "mgladbach",
    "cologne": "koln",
    "athleticclub": "athbilbao",
    "atleticomadrid": "athmadrid",
    "espanyol": "espanol",
    "parissaintgermain": "parissg",
    "rayovallecano": "vallecano",
}

SYS_PROMPT = """你是足球赛前简报编辑。输入是若干场比赛的结构化数据，其中结论句/比分句/伤停句/缺口句已按格式写好。

每场比赛输出：二级标题「## 主队 vs 客队（联赛，北京时间 时间）」，然后是正文 5 行，行间不空行、不加列表符号、不加粗：

第 1 行：原样照抄输入的「结论句」，一个字都不改。
第 2 行：原样照抄输入的「比分句」。
第 3 行：把输入的「支撑」「背离」组织成一句，格式「支撑：…；背离：…。」——支撑为空写「支撑：无。」，背离为空写「背离：无。」，两项都空写「支撑与背离：均无。」；只能搬用输入里的句子，可以删掉重复的队名，不得改数字。
第 4 行：原样照抄输入的「伤停句」。
第 5 行：原样照抄输入的「缺口句」。

硬规则：
1. 第 1、2、4、5 行只做照抄，不得改写、不得补充概率、不得插入输入里没有的数字或判断。
2. 第 3 行不得新增任何输入里没有的判断、趋势、结论或数字。
3. 不得出现投注、下注、资金、仓位、盈利相关的表述或建议。
4. 队名一律用输入给的中文名；若某队给的是英文，则两队都用英文，同一句内不得中英混用。
5. 不写开场白、不写小结、不写过渡句，不用感叹号。
6. 输出 Markdown，不要额外解释。
7. 若输入里有「市场对比」，在第 3 行后加一句并列写出「纯模型」与「市场去水」的胜平负百分比，并说明最终概率按给定「市场权重」融合；不自行计算差值。若输入写「未提供市场赔率」，正文不要出现市场、赔率、盘口等字样。
8. 标了「杯赛」的场次只写模型概率和两队攻防强弱，禁止与联赛概率横向比较，禁止说「样本充足」这类结论，样本年份与场次只能照抄「口径」字段。"""


def log(msg):
    line = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S") + "  " + msg
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_env():
    conf = {}
    for path in (ENV_FILE, os.path.join(ROOT, ".env")):
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                conf.setdefault(key.strip(), value.strip())
    for key in ("GITHUB_TOKEN", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        if os.environ.get(key):
            conf.setdefault(key, os.environ[key])
    conf.setdefault("LLM_BASE_URL", "https://api.deepseek.com")
    conf.setdefault("LLM_MODEL", "deepseek-chat")
    return conf


def get_json(url, timeout=40):
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def post_json(url, payload, headers, timeout=180):
    req = Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                  headers={"Content-Type": "application/json", "User-Agent": UA, **headers})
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
    return "".join(words)


CURRENT = {}
for league_id, cn, _slug, teams in LEAGUES:
    for team in teams:
        CURRENT.setdefault(norm(team), (league_id, cn, team))

MODEL = {}
for league_id in sorted({lid for lid, _cn, _s, _t in LEAGUES}):
    path = os.path.join(ROOT, "models", "leagues", "%s.json" % league_id)
    if not os.path.exists(path):
        continue
    with open(path, "r", encoding="utf-8") as fh:
        teams = (json.load(fh).get("teams") or {})
    MODEL[league_id] = {norm(name): name for name in teams}


def best_match(key, table):
    best = None
    for cand in table:
        if len(cand) < 4 or len(key) < 4:
            continue
        if cand in key or key in cand:
            if best is None or len(cand) > len(best):
                best = cand
    return best


def resolve_current(raw):
    key = norm(raw)
    if not key:
        return None
    if key in CURRENT:
        return CURRENT[key]
    cand = best_match(key, CURRENT)
    return CURRENT[cand] if cand else None


def model_name(league_id, team):
    key = norm(team)
    key = ALIAS.get(key, key)
    table = MODEL.get(league_id) or {}
    if key in table:
        return table[key]
    cand = best_match(key, table)
    return table[cand] if cand else None


def _now():
    """当前时间；测试时可用 BRIEF_NOW 覆盖（ISO 格式，带时区）。"""
    override = os.environ.get("BRIEF_NOW")
    if override:
        return datetime.fromisoformat(override)
    return datetime.now(timezone.utc)


def fixtures(conf, days=2, now=None):
    now = now or _now()
    horizon = now + timedelta(hours=36)
    out = []
    for league_id, cn, slug, teams in LEAGUES:
        for offset in range(days):
            ds = (now + timedelta(days=offset)).strftime("%Y%m%d")
            url = ("https://site.api.espn.com/apis/site/v2/sports/soccer/%s/"
                   "scoreboard?dates=%s" % (slug, ds))
            try:
                data = get_json(url)
            except Exception as exc:  # noqa: BLE001
                log("[赛程] %s %s 拉取失败: %s" % (cn, ds, exc))
                continue
            for event in data.get("events", []):
                state = (((event.get("status") or {}).get("type") or {}).get("state") or "")
                if state == "post":
                    continue
                start = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
                if not (now - timedelta(minutes=30) <= start <= horizon):
                    continue
                comp = (event.get("competitions") or [{}])[0]
                sides = {}
                for competitor in comp.get("competitors", []):
                    sides[competitor.get("homeAway")] = (competitor.get("team") or {}).get("displayName", "")
                home_raw, away_raw = sides.get("home", ""), sides.get("away", "")
                home, away = resolve_current(home_raw), resolve_current(away_raw)
                if not home or not away:
                    continue
                if home[0] != league_id or away[0] != league_id:
                    continue
                home_model = model_name(league_id, home[2])
                away_model = model_name(league_id, away[2])
                if not home_model or not away_model:
                    log("[赛程] 模型缺队名，跳过 %s vs %s" % (home[2], away[2]))
                    continue
                out.append({
                    "league": cn, "leagueId": league_id,
                    "home": home[2], "away": away[2],
                    "homeModel": home_model, "awayModel": away_model,
                    "start": start, "startCst": start.astimezone(CST).strftime("%m-%d %H:%M"),
                })
    out.sort(key=lambda item: item["start"])
    return out


CUP_SOURCES = [
    ("欧冠", "uefa.champions", "ucl"),
    ("欧联杯", "uefa.europa", "europa"),
]
CUP_CALIBER = {
    "ucl": {"kind": "杯赛", "sample": "欧冠近三季 502 场", "full": "近三季欧冠 502 场真实比分训练"},
    "europa": {"kind": "杯赛", "sample": "欧联杯近两季 378 场", "full": "近两季欧联杯 378 场真实比分训练"},
    "eng2": {"kind": "次级联赛", "sample": "英冠近三季 1249 场", "full": "近三季英冠 1249 场真实比分训练"},
    "esp2": {"kind": "次级联赛", "sample": "西乙近三季 994 场", "full": "近三季西乙 994 场真实比分训练"},
    "jpn1": {"kind": "其他联赛", "sample": "日职近三季 1089 场", "full": "近三季日职 1089 场真实比分训练"},
    "bra1": {"kind": "其他联赛", "sample": "巴西甲近三季 923 场", "full": "近三季巴西甲 923 场真实比分训练"},
}
# 当期赔率源只覆盖英超/西甲，匹配率长期为 0；默认关闭，需要时用 BRIEF_ODDS=1 打开。
ODDS_ENABLED = os.environ.get("BRIEF_ODDS", "0") == "1"

_CUP_TEAMS = {}
_CUP_MODELS = {}
_LEAGUE_TEAMS = None
_LEAGUE_LABELS = {"epl": "英超", "laliga": "西甲", "seriea": "意甲",
                  "bundesliga": "德甲", "ligue1": "法甲"}
_LEAGUE_FILES = {
    "epl": "models/leagues/epl.json",
    "laliga": "models/leagues/laliga.json",
    "seriea": "models/leagues/seriea.json",
    "bundesliga": "models/leagues/bundesliga.json",
    "ligue1": "models/leagues/ligue1.json",
}


def cup_model(cup_id):
    if cup_id not in _CUP_MODELS:
        path = os.path.join(ROOT, "models", "cups", "%s.json" % cup_id)
        with open(path, encoding="utf-8") as fh:
            _CUP_MODELS[cup_id] = json.load(fh)
        _CUP_TEAMS[cup_id] = set(_CUP_MODELS[cup_id].get("teams", {}).keys())
    return _CUP_MODELS[cup_id]


def cup_model_teams(cup_id):
    if cup_id not in _CUP_TEAMS:
        try:
            cup_model(cup_id)
        except Exception as exc:  # noqa: BLE001
            log("[杯赛] 读取模型失败：%s" % exc)
            _CUP_TEAMS[cup_id] = set()
    return _CUP_TEAMS.get(cup_id) or set()


def league_teams():
    global _LEAGUE_TEAMS
    if _LEAGUE_TEAMS is None:
        _LEAGUE_TEAMS = {}
        for lid, rel in _LEAGUE_FILES.items():
            path = os.path.join(ROOT, rel)
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception as exc:  # noqa: BLE001
                log("[杯赛] 读联赛模型 %s 失败：%s" % (rel, exc))
                continue
            for name, params in (data.get("teams") or {}).items():
                _LEAGUE_TEAMS[norm(name)] = {
                    "league": lid, "ref": name,
                    "attack": params.get("attack", 0), "defense": params.get("defense", 0),
                }
    return _LEAGUE_TEAMS


def cup_to_cup_prior(raw, cup_id):
    """目标杯赛没有该队时，从另一项欧战借参数（按 crossPrior 偏移换算）。"""
    if cup_id == "ucl":
        source_id, sign = "europa", 1.0
    elif cup_id == "europa":
        source_id, sign = "ucl", -1.0
    else:
        return None
    try:
        source = cup_model(source_id)
        reference = cup_model("europa")
    except Exception:  # noqa: BLE001
        return None
    teams = source.get("teams") or {}
    if raw not in teams:
        return None
    cross = (reference.get("meta") or {}).get("crossPrior") or {}
    return {
        "attack": teams[raw]["attack"] + sign * float(cross.get("attack", 0)),
        "defense": teams[raw]["defense"] + sign * float(cross.get("defense", 0)),
        "league": source_id, "ref": raw,
        "sourceLabel": "欧冠" if source_id == "ucl" else "欧联杯",
    }


def prior_for(raw, cup_id):
    """找某队的先验参数：先借另一项欧战数据，再退到国内联赛。找不到返回 None。"""
    hit = cup_to_cup_prior(raw, cup_id)
    if hit:
        return hit
    model = cup_model(cup_id)
    offsets = ((model.get("meta") or {}).get("prior") or {}).get("offsets") or {}
    key = norm(raw)
    key = ALIAS.get(key, key)
    found = league_teams().get(key)
    if not found:
        for cand, val in league_teams().items():
            if len(cand) >= 5 and (cand in key or key in cand):
                found = val
                break
    if not found or found["league"] not in offsets:
        return None
    offset = offsets[found["league"]]
    return {
        "attack": found["attack"] + offset.get("attack", 0),
        "defense": found["defense"] + offset.get("defense", 0),
        "league": found["league"], "ref": found["ref"],
        "sourceLabel": _LEAGUE_LABELS.get(found["league"], found["league"]),
    }


def cup_predict_model(cup_id, extra):
    """把缺队用联赛先验补进杯赛模型副本，返回 (临时模型路径, 补进来的队)。"""
    model = json.loads(json.dumps(cup_model(cup_id)))
    added = {}
    for name in extra:
        prior = prior_for(name, cup_id)
        if not prior:
            continue
        model["teams"][name] = {"attack": prior["attack"], "defense": prior["defense"]}
        added[name] = prior
    if not added:
        return None, {}
    fingerprint = str(abs(hash(tuple(sorted(extra)))) % 1000000)
    path = os.path.join("/tmp", "cupmodel_%s_%s.json" % (cup_id, fingerprint))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(model, fh)
    return path, added


def cup_fixtures(days=2, now=None):
    """抓杯赛赛程；缺样本的队先尝试联赛先验补，连先验也没有就不出概率。"""
    now = now or _now()
    horizon = now + timedelta(hours=36)
    events = []
    for cn, slug, cup_id in CUP_SOURCES:
        for offset in range(days):
            ds = (now + timedelta(days=offset)).strftime("%Y%m%d")
            url = ("https://site.api.espn.com/apis/site/v2/sports/soccer/%s/"
                   "scoreboard?dates=%s" % (slug, ds))
            try:
                data = get_json(url)
            except Exception as exc:  # noqa: BLE001
                log("[杯赛] %s %s 拉取失败: %s" % (cn, ds, exc))
                continue
            for event in data.get("events", []):
                state = (((event.get("status") or {}).get("type") or {}).get("state") or "")
                if state == "post":
                    continue
                start = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
                if not (now - timedelta(minutes=30) <= start <= horizon):
                    continue
                comp = (event.get("competitions") or [{}])[0]
                sides = {}
                for competitor in comp.get("competitors", []):
                    sides[competitor.get("homeAway")] = (competitor.get("team") or {}).get("displayName", "")
                home, away = sides.get("home", ""), sides.get("away", "")
                if home and away:
                    events.append({"cn": cn, "cupId": cup_id, "home": home, "away": away, "start": start})

    missing_by_cup = {}
    for item in events:
        known = cup_model_teams(item["cupId"])
        for name in (item["home"], item["away"]):
            if name not in known:
                missing_by_cup.setdefault(item["cupId"], set()).add(name)

    paths = {}
    added_all = {}
    for cup_id, names in missing_by_cup.items():
        path, added = cup_predict_model(cup_id, sorted(names))
        paths[cup_id] = path
        added_all.update(added)
    if added_all:
        log("[杯赛] 用联赛先验补入 %d 队：%s" % (
            len(added_all), "、".join("%s(%s)" % (n, v["league"]) for n, v in added_all.items())))

    out, skipped = [], []
    for item in events:
        cup_id = item["cupId"]
        known = cup_model_teams(cup_id)
        effective = set(known) | set(added_all)
        if item["home"] not in effective or item["away"] not in effective:
            lack = "、".join(x for x in (item["home"], item["away"]) if x not in effective)
            skipped.append("%s %s vs %s（模型无 %s 的样本）" % (item["cn"], item["home"], item["away"], lack))
            continue
        prior_teams = [x for x in (item["home"], item["away"]) if x not in known]
        out.append({
            "league": item["cn"], "leagueId": cup_id, "cupId": cup_id, "isCup": True,
            "home": item["home"], "away": item["away"],
            "homeModel": item["home"], "awayModel": item["away"],
            "modelPath": paths.get(cup_id) or ("models/cups/%s.json" % cup_id),
            "priorTeams": prior_teams,
            "priorInfo": {name: added_all[name] for name in prior_teams if name in added_all},
            "start": item["start"], "startCst": item["start"].astimezone(CST).strftime("%m-%d %H:%M"),
        })
    out.sort(key=lambda item: item["start"])
    return out, skipped


FIXTURES_URL = "https://football-data.co.uk/fixtures.csv"
ODDS_DIVS = {"E0": "epl", "SP1": "laliga", "D1": "bundesliga", "I1": "seriea", "F1": "ligue1"}
_ODDS_CACHE = {}


def _okey(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def fetch_odds():
    """抓 football-data.co.uk 当期赛程赔率，返回 {(主队key, 客队key): (h, d, a)}。抓不到返回空。"""
    if _ODDS_CACHE:
        return _ODDS_CACHE
    try:
        req = Request(FIXTURES_URL, headers={"User-Agent": UA})
        raw = urlopen(req, timeout=25).read().decode("utf-8-sig", errors="replace")
    except Exception as exc:
        log("[赔率] 抓取失败：%s" % exc)
        return {}
    import csv as _csv
    import io as _io
    try:
        rows = list(_csv.DictReader(_io.StringIO(raw)))
    except Exception as exc:
        log("[赔率] 解析失败：%s" % exc)
        return {}
    for row in rows:
        if (row.get("Div") or "").strip() not in ODDS_DIVS:
            continue
        h, d, a = row.get("AvgH"), row.get("AvgD"), row.get("AvgA")
        if not (h and d and a):
            h, d, a = row.get("B365H"), row.get("B365D"), row.get("B365A")
        try:
            vals = (float(h), float(d), float(a))
        except (TypeError, ValueError):
            continue
        if min(vals) <= 1.0:
            continue
        _ODDS_CACHE[(_okey(row.get("HomeTeam")), _okey(row.get("AwayTeam")))] = vals
    log("[赔率] 抓到 %d 场五大联赛当期赔率" % len(_ODDS_CACHE))
    return _ODDS_CACHE


def predict_one(game):
    model_path = game.get("modelPath") or (
        ("models/cups/%s.json" % game["cupId"]) if game.get("isCup")
        else ("models/leagues/%s.json" % game["leagueId"]))
    cmd = [
        "node", "src/cli.js", "predict",
        "--model", model_path,
        "--home", game["homeModel"], "--away", game["awayModel"],
        "--match-date", game["start"].strftime("%Y-%m-%d"),
    ]
    if not game.get("isCup"):
        cmd += ["--availability", "data/availability.json"]
    odds = game.get("odds")
    if odds:
        cmd += ["--odds", "%.2f,%.2f,%.2f" % odds]
    cmd.append("--json")
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "").strip()[:300])
    return json.loads(proc.stdout)


DIRECTION_ZH = {"home": "主胜", "draw": "平局", "away": "客胜"}
LEVEL_ZH = {"high": "高", "medium": "中", "low": "低"}
TEAM_ZH_PATHS = (
    os.path.join(ROOT, "data", "teams_zh.json"),
    "/home/user/Doubao/chats/38458211502321410/repo/tools/data/teams_zh.json",
)
_TEAM_ZH = {}


def _norm_key(name):
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _loose_key(name):
    drop = {"fc", "cf", "sc", "ac", "as", "ss", "us", "sv", "fk", "bk", "if", "ik",
            "sk", "cd", "ca", "club", "de", "the", "cp", "cfc", "afc"}
    parts = [p for p in re.split(r"[\s\.\-]+", str(name or "")) if p]
    kept = [p for p in parts if _norm_key(p) not in drop]
    return _norm_key("".join(kept)) or _norm_key(name)


def load_teams_zh():
    """队名中文表来自安卓工程 MatchFetcher.kt 的 TEAM_MAP/EN_TO_CN，缺失时静默降级为英文。"""
    global _TEAM_ZH
    if _TEAM_ZH:
        return _TEAM_ZH
    data = {}
    for path in TEAM_ZH_PATHS:
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            break
        except (OSError, ValueError):
            data = {}
    cn = data.get("cn") or {}
    alias = data.get("alias") or {}
    index = {}
    for key, value in cn.items():
        if value:
            index.setdefault(_norm_key(key), value)
            index.setdefault(_loose_key(key), value)
    for key, target in alias.items():
        value = cn.get(target)
        if value:
            index.setdefault(_norm_key(key), value)
            index.setdefault(_loose_key(key), value)
    _TEAM_ZH = {"cn": cn, "alias": alias, "index": index}
    return _TEAM_ZH


def team_zh(name):
    table = load_teams_zh()
    if name in table["cn"]:
        return table["cn"][name]
    target = table["alias"].get(name)
    if target and table["cn"].get(target):
        return table["cn"][target]
    for key in (_norm_key(name), _loose_key(name)):
        if key in table["index"]:
            return table["index"][key]
    hits = {value for key, value in table["index"].items()
            if len(key) >= 6 and len(_loose_key(name)) >= 6
            and (key in _loose_key(name) or _loose_key(name) in key)}
    return hits.pop() if len(hits) == 1 else None


_ZH_RE = []


def zh_regex():
    if not _ZH_RE:
        table = load_teams_zh()["cn"]
        keys = sorted(table, key=len, reverse=True)
        if not keys:
            _ZH_RE.append((None, table))
        else:
            pattern = re.compile(r"(?<![A-Za-z])(" + "|".join(re.escape(k) for k in keys) + r")(?![A-Za-z])")
            _ZH_RE.append((pattern, table))
    return _ZH_RE[0]


def zh_ize(text):
    """把事实句里的英文队名整体换成中文；替换不了的保留英文，交给 display_names 兜底。"""
    pattern, table = zh_regex()
    if not pattern:
        return text
    return pattern.sub(lambda m: table[m.group(1)], text)


def display_names(game):
    """同一条里要么全中文、要么全英文，避免中英混排。"""
    home, away = team_zh(game["home"]), team_zh(game["away"])
    if home and away:
        return home, away
    return game["home"], game["away"]


def score_direction(score):
    try:
        left, right = [int(part) for part in str(score).split("-")]
    except (TypeError, ValueError):
        return None
    return "home" if left > right else ("away" if right > left else "draw")


def score_block(prediction, fav_outcome):
    rows = [{"比分": str(item.get("score")), "概率": pct(item.get("probability"))}
            for item in (prediction.get("topScorelines") or [])[:6]]
    top = rows[0] if rows else None
    lead = next((row for row in rows if score_direction(row["比分"]) == fav_outcome), None)
    rest = [row for row in rows if row is not lead and row is not top][:2]
    return {"首推": lead, "整体最高": top, "候选": rest}


def injury_block(availability, home_label, away_label):
    """攻防调整 → 人话：正 attack 进球更多，正 defence 失球更多（因子乘在对手 λ 上）。"""
    out = {}
    for side, label, other in (("home", home_label, away_label), ("away", away_label, home_label)):
        adj = availability.get(side) or {}
        attack = float(adj.get("attackAdjustment") or 0)
        defense = float(adj.get("defenseAdjustment") or 0)
        if abs(attack) < 1e-9 and abs(defense) < 1e-9:
            continue
        impact = attack - defense
        if impact > 0.01:
            lean = "对%s有利，不利于%s" % (label, other)
        elif impact < -0.01:
            lean = "对%s不利，利于%s" % (label, other)
        else:
            lean = "对双方影响接近抵消"
        out[side] = {
            "队名": label,
            "进攻": (("%+.1f%%" % (attack * 100)) if abs(attack) > 1e-9 else "无调整"),
            "进攻方向": ("进球预期上升" if attack > 0.01 else ("进球预期下降" if attack < -0.01 else "")),
            "防守": (("%+.1f%%" % (defense * 100)) if abs(defense) > 1e-9 else "无调整"),
            "防守方向": ("失球预期上升" if defense > 0.01 else ("失球预期下降" if defense < -0.01 else "")),
            "综合": lean,
        }
    return out


def brief_input(game, prediction):
    analysis = prediction.get("analysis") or {}
    probs = prediction.get("probabilities") or {}
    pure = prediction.get("pureProbabilities") or {}
    blend = prediction.get("marketBlend") or {}
    market = blend.get("marketProbabilities") or {}
    availability = prediction.get("availability") or {}
    probability = {
        "主胜": pct(probs.get("home")), "平局": pct(probs.get("draw")), "客胜": pct(probs.get("away")),
    }
    market_block = None
    if blend.get("applied") and market:
        market_block = {
            "纯模型": {"主胜": pct(pure.get("home")), "平局": pct(pure.get("draw")), "客胜": pct(pure.get("away"))},
            "市场去水": {"主胜": pct(market.get("home")), "平局": pct(market.get("draw")), "客胜": pct(market.get("away"))},
            "市场权重": pct(blend.get("weight")),
        }
    if game.get("isCup"):
        info = CUP_CALIBER.get(game.get("cupId"), {})
        caliber = "%s｜%s，无市场赔率源" % (info.get("kind", "杯赛"), info.get("full", "本赛事历史比分训练"))
    else:
        caliber = ("联赛｜联赛历史数据训练，含市场赔率校正" if ODDS_ENABLED
                   else "联赛｜联赛历史数据训练")
    if game.get("priorInfo"):
        parts = ["%s 无本赛事样本，按%s数据估计" % (name, info.get("sourceLabel") or info.get("league", ""))
                 for name, info in game["priorInfo"].items()]
        caliber += "；" + "、".join(parts)
    home_zh, away_zh = display_names(game)
    home_label, away_label = home_zh, away_zh

    favorite = analysis.get("favorite") or {}
    fav_outcome = favorite.get("outcome")
    fav_label = favorite.get("label") or DIRECTION_ZH.get(fav_outcome, "")
    fav_prob = favorite.get("probability")
    if fav_prob is None:
        fav_prob = probs.get(fav_outcome)
    second_label = DIRECTION_ZH.get(favorite.get("secondOutcome"), "")
    margin = favorite.get("margin")
    if margin is None and fav_prob is not None:
        others = [probs.get(key) or 0 for key in ("home", "draw", "away") if key != fav_outcome]
        margin = float(fav_prob) - max(others) if others else 0

    factors = analysis.get("factors") or []
    banned = BAD_PHRASES if ODDS_ENABLED else BAD_PHRASES + ("市场", "赔率", "盘口")
    support, diverge = [], []
    for factor in factors:
        if factor.get("key") in ("availability", "favorite"):
            continue  # 伤停与方向已由结论行/伤停行承接，不重复
        text = factor.get("text") or ""
        if not text or any(word in text for word in banned):
            continue
        text = zh_ize(text)
        text = re.sub(r"(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])", "", text)
        direction = factor.get("direction")
        if direction == fav_outcome:
            support.append(text)
        elif direction in ("home", "draw", "away"):
            diverge.append(text)
    support.sort(key=lambda item: 0 if "百分" not in item else 1)
    confidence = analysis.get("confidence") or {}
    notes = [str(note).replace("市场", "外部") for note in (confidence.get("notes") or [])]
    GENERIC_NOTES = ("近期样本少于 8 场", "未融合赛前外部概率")
    gaps = [note for note in notes if note not in GENERIC_NOTES]

    level_zh = LEVEL_ZH.get(confidence.get("level"), confidence.get("level") or "未知")
    margin_txt = ("%.1fpt" % (float(margin) * 100)) if margin is not None else "无"
    others = [("%s %s" % (label, pct(probs.get(key))))
              for label, key in (("主胜", "home"), ("平局", "draw"), ("客胜", "away"))
              if key != fav_outcome]
    conclusion = "模型结论：%s %s（%s），领先次选%s %s，置信度%s（分 %s）。" % (
        fav_label, pct(fav_prob), "、".join(others), second_label or "无", margin_txt,
        level_zh, confidence.get("score"))

    scores = score_block(prediction, fav_outcome)
    goals = prediction.get("expectedGoals") or {}
    score_parts = ["预期进球 %.2f-%.2f" % (goals.get("home", 0), goals.get("away", 0))]
    if scores["首推"]:
        score_parts.append("首推比分 %s（%s）" % (scores["首推"]["比分"], scores["首推"]["概率"]))
    if scores["候选"]:
        score_parts.append("候选比分 " + "、".join("%s（%s）" % (c["比分"], c["概率"]) for c in scores["候选"]))
    if scores["整体最高"] and scores["整体最高"] is not scores["首推"]:
        score_parts.append("整体最高 %s（%s）" % (scores["整体最高"]["比分"], scores["整体最高"]["概率"]))
    if not scores["首推"]:
        score_parts.append("本场无与结论方向一致的比分")
    score_line = "；".join(score_parts) + "。"

    injuries = injury_block(availability, home_label, away_label)
    injury_parts = []
    for side in ("home", "away"):
        item = injuries.get(side)
        if not item:
            continue
        detail = []
        for key, note in (("进攻", "进攻方向"), ("防守", "防守方向")):
            value = item[key]
            if value == "无调整":
                detail.append("%s 无调整" % key)
            else:
                detail.append("%s %s（%s）" % (key, value, item[note]))
        injury_parts.append("%s %s，综合%s" % (item["队名"], "，".join(detail), item["综合"]))
    injury_line = ("伤停：" + "；".join(injury_parts) + "。") if injury_parts else "伤停：本场无伤停修正。"
    gap_line = ("本场缺口：" + "；".join(gaps) + "。") if gaps else "本场无额外缺口。"

    return {
        "对阵": "%s vs %s（%s，北京时间 %s）" % (home_label, away_label, game["league"], game["startCst"]),
        "中文队名": {"主队": home_label, "客队": away_label},
        "口径": caliber,
        "模型概率": probability,
        "市场对比": market_block if market_block else "未提供市场赔率",
        "结论句": conclusion,
        "比分句": score_line,
        "伤停句": injury_line,
        "缺口句": gap_line,
        "结论": {
            "方向": fav_label,
            "概率": pct(fav_prob),
            "次选": second_label,
            "次选概率": pct(favorite.get("secondProbability")),
            "领先": margin_txt,
            "置信级": level_zh,
            "置信分": confidence.get("score"),
        },
        "支撑": support[:2],
        "背离": diverge[:2],
    }


def pct(value):
    if value is None:
        return "无"
    return "%.1f%%" % (float(value) * 100)


BAD_PHRASES = ("样本偏少", "样本较少", "样本不足", "样本量小", "波动较大", "状态波动",
               "状态起伏", "主场优势", "实力差距", "交锋占优")


def scrub(text):
    """删掉 LLM 自己加的定性判断句，数字与事实保留；整行删空则原样保留，避免断句。"""
    banned = BAD_PHRASES if ODDS_ENABLED else BAD_PHRASES + ("赔率", "盘口", "水位", "市场")
    out = []
    for line in text.split("\n"):
        if not line.strip():
            out.append(line)
            continue
        pieces = re.split(r"(?<=[。；])", line)
        kept = "".join(p for p in pieces if not any(word in p for word in banned))
        out.append(kept if kept.strip() else line)
    return "\n".join(out)


def llm_brief(games_payload, conf):
    prompt = ("以下是 %d 场比赛的结构化数据，请按规则写成中文赛前简报，每场独立一段:\n\n%s"
              % (len(games_payload), json.dumps(games_payload, ensure_ascii=False, indent=1)))
    base = conf.get("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")
    payload = {
        "model": conf.get("LLM_MODEL", "deepseek-chat"),
        "messages": [{"role": "system", "content": SYS_PROMPT},
                     {"role": "user", "content": prompt}],
        "temperature": 0.3,
    }
    result = post_json(base + "/chat/completions", payload,
                       {"Authorization": "Bearer " + conf.get("LLM_API_KEY", "")})
    return result["choices"][0]["message"]["content"].strip()


def github_put(path, text, message, token):
    api = "https://api.github.com/repos/%s/contents/%s" % (GITHUB_REPO, path)
    headers = {"Authorization": "token " + token, "Accept": "application/vnd.github+json"}
    sha = None
    req = Request(api + "?ref=" + GITHUB_BRANCH, headers={"User-Agent": UA, **headers})
    try:
        with urlopen(req, timeout=40) as resp:
            sha = json.loads(resp.read().decode("utf-8")).get("sha")
    except HTTPError as err:
        if err.code != 404:
            raise
    body = {"message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "branch": GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    req = Request(api, data=json.dumps(body).encode("utf-8"), method="PUT",
                  headers={"Content-Type": "application/json", "User-Agent": UA, **headers})
    with urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8")).get("commit", {}).get("sha", "")[:7]


def main():
    dry = "--dry" in sys.argv
    conf = load_env()
    log("=== 简报开始 ===")

    now = _now()
    league_games = fixtures(conf, now=now)
    cup_games, cup_skipped = cup_fixtures(now=now)
    games = sorted(league_games + cup_games, key=lambda item: item["start"])
    if not games:
        log("未来 36 小时内无比赛（含杯赛），本次不生成简报")
        for item in cup_skipped:
            log("[杯赛] 跳过 %s" % item)
        return 0
    log("找到 %d 场比赛（联赛 %d、杯赛 %d）" % (len(games), len(league_games), len(cup_games)))
    for item in cup_skipped:
        log("[杯赛] 跳过 %s" % item)

    if ODDS_ENABLED:
        odds_map = fetch_odds()
        matched = 0
        for game in games:
            odds = odds_map.get((_okey(game["homeModel"]), _okey(game["awayModel"])))
            if odds:
                game["odds"] = odds
                matched += 1
        log("赔率匹配 %d/%d 场" % (matched, len(games)))
    else:
        log("赔率源已关闭（BRIEF_ODDS=0），本次只出纯模型概率")

    payloads, failed = [], []
    for game in games:
        try:
            prediction = predict_one(game)
        except Exception as exc:  # noqa: BLE001
            failed.append("%s vs %s: %s" % (game["home"], game["away"], exc))
            continue
        payloads.append((game, brief_input(game, prediction)))
    log("成功 %d 场，失败 %d 场" % (len(payloads), len(failed)))
    if not payloads:
        log("没有可用比赛，终止")
        return 1

    try:
        body = scrub(llm_brief([item for _g, item in payloads], conf))
    except Exception as exc:  # noqa: BLE001
        log("LLM 生成失败: %s" % exc)
        return 1

    day = now.astimezone(CST).strftime("%Y-%m-%d")
    first_cst = payloads[0][0]["start"].astimezone(CST).strftime("%m-%d")
    last_cst = payloads[-1][0]["start"].astimezone(CST).strftime("%m-%d")
    label = first_cst if first_cst == last_cst else "%s~%s" % (first_cst, last_cst)
    header = ("# %s 赛前简报（%s）\n\n"
              "> 数据来源：赛程来自公开接口，概率与伤停修正由本地模型计算；本简报仅做表达整理，不含投注建议。\n\n"
              "> 全局边界：以下概率均为模型输出，单场结果存在随机性；本批未接入外部概率校准，样本窗不足 8 场的场次置信度已相应下调，低置信场次只宜看方向与比分区间。\n\n"
              % (day, label))
    md = header + body.strip() + "\n\n---\n\n**本场次清单**\n\n"
    for game, _item in payloads:
        home_label, away_label = display_names(game)
        if game.get("isCup"):
            tag = "｜%s" % CUP_CALIBER.get(game.get("cupId"), {}).get("kind", "杯赛")
        elif not ODDS_ENABLED:
            tag = ""
        else:
            tag = "｜含市场价" if game.get("odds") else "｜无市场价"
        md += "- %s %s vs %s（北京时间 %s）%s\n" % (
            game["league"], home_label, away_label, game["startCst"], tag)
    league_payloads = [(g, i) for g, i in payloads if not g.get("isCup")]
    if league_payloads and ODDS_ENABLED:
        covered = sum(1 for g, _i in league_payloads if g.get("odds"))
        by_league = {}
        for g, _i in league_payloads:
            stat = by_league.setdefault(g["league"], [0, 0])
            stat[1] += 1
            if g.get("odds"):
                stat[0] += 1
        md += ("\n**市场赔率覆盖**：%d/%d 场（%s），无市场价的场次只给纯模型概率。\n"
               % (covered, len(league_payloads),
                  "、".join("%s %d/%d" % (k, v[0], v[1]) for k, v in by_league.items())))
    cup_samples = []
    for cid, info in CUP_CALIBER.items():
        if any(g.get("cupId") == cid for g, _i in payloads):
            cup_samples.append(info["sample"])
    if cup_samples:
        md += ("\n**附加赛事口径**：样本为%s真实比分；这些赛事没有公开赔率可用，概率为纯模型输出，"
               "不与五大联赛概率横向比较。\n" % "、".join(cup_samples))
    pending = list(failed) + list(cup_skipped)
    if pending:
        md += "\n**未生成**\n\n" + "\n".join("- %s" % item for item in pending) + "\n"

    os.makedirs(BRIEF_DIR, exist_ok=True)
    date_path = os.path.join(BRIEF_DIR, "%s.md" % day)
    latest_path = os.path.join(BRIEF_DIR, "latest.md")
    with open(date_path, "w", encoding="utf-8") as fh:
        fh.write(md)
    with open(latest_path, "w", encoding="utf-8") as fh:
        fh.write(md)
    log("已写出 %s（%d 场）" % (date_path, len(payloads)))

    if dry:
        log("--dry 模式，不推送")
        return 0

    token = conf.get("GITHUB_TOKEN", "")
    if not token:
        log("缺少 GITHUB_TOKEN")
        return 1
    sha1 = github_put("briefs/%s.md" % day, md, "brief %s" % day, token)
    sha2 = github_put("briefs/latest.md", md, "brief latest", token)
    log("已推送 briefs/%s.md (%s) 与 briefs/latest.md (%s)" % (day, sha1, sha2))
    log("=== 简报结束 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
