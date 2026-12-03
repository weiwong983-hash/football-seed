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
}

SYS_PROMPT = """你是足球赛前简报编辑。输入是若干场比赛的结构化数据。

请写一篇中文赛前简报，规则：
1. 每场比赛一段，80~120 字，包含：模型结论（胜平负概率）、支撑因素、风险提示。
2. 所有数字必须与输入完全一致，不得四舍五入到不同精度、不得自行计算、不得新增任何输入里没有的数字。
3. 只做表达转换，不做额外推断；不得预测输入之外的内容（如伤病后续、转会、天气）。
4. 不得出现任何投注、下注、资金、仓位、盈利相关的表述或建议。
5. 语气像体育媒体赛前前瞻，客观、克制，不夸张。
6. 输出 Markdown，不要额外解释。
7. 若某队“伤停修正”的进攻或防守调整绝对值 ≥10%，必须用一句话点出，数字照抄输入。
8. 每场用二级标题「## 主队 vs 客队（联赛，北京时间 时间）」，正文一段。"""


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


def fixtures(conf, days=2):
    now = datetime.now(timezone.utc)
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


def predict_one(game):
    cmd = [
        "node", "src/cli.js", "predict",
        "--model", "models/leagues/%s.json" % game["leagueId"],
        "--home", game["homeModel"], "--away", game["awayModel"],
        "--match-date", game["start"].strftime("%Y-%m-%d"),
        "--availability", "data/availability.json",
        "--json",
    ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "").strip()[:300])
    return json.loads(proc.stdout)


def brief_input(game, prediction):
    analysis = prediction.get("analysis") or {}
    probs = prediction.get("probabilities") or {}
    availability = prediction.get("availability") or {}
    return {
        "对阵": "%s vs %s（%s，北京时间 %s）" % (game["home"], game["away"], game["league"], game["startCst"]),
        "模型概率": {"主胜": pct(probs.get("home")), "平局": pct(probs.get("draw")), "客胜": pct(probs.get("away"))},
        "预期比分": "%.2f - %.2f" % (prediction.get("expectedGoals", {}).get("home", 0),
                                   prediction.get("expectedGoals", {}).get("away", 0)),
        "双方进球": pct(prediction.get("bothTeamsScore")),
        "大2.5": pct((prediction.get("totals") or {}).get("2.5")),
        "最可能比分": [item.get("score") for item in (prediction.get("topScorelines") or [])[:3]],
        "置信度": "%s（分 %s）" % (analysis.get("confidence", {}).get("level", ""),
                               analysis.get("confidence", {}).get("score", "")),
        "摘要": analysis.get("summary", ""),
        "关键因素": [factor.get("text", "") for factor in (analysis.get("factors") or [])],
        "风险": (analysis.get("risks") or [])[:3],
        "伤停修正": {
            "主队": {"进攻": pct((availability.get("home") or {}).get("attackAdjustment")),
                     "防守": pct((availability.get("home") or {}).get("defenseAdjustment"))},
            "客队": {"进攻": pct((availability.get("away") or {}).get("attackAdjustment")),
                     "防守": pct((availability.get("away") or {}).get("defenseAdjustment"))},
        },
    }


def pct(value):
    if value is None:
        return "无"
    return "%.1f%%" % (float(value) * 100)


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

    games = fixtures(conf)
    if not games:
        log("未来 36 小时内无五大联赛比赛，本次不生成简报")
        return 0
    log("找到 %d 场比赛" % len(games))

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
        body = llm_brief([item for _g, item in payloads], conf)
    except Exception as exc:  # noqa: BLE001
        log("LLM 生成失败: %s" % exc)
        return 1

    day = datetime.now(CST).strftime("%Y-%m-%d")
    first_cst = payloads[0][0]["start"].astimezone(CST).strftime("%m-%d")
    last_cst = payloads[-1][0]["start"].astimezone(CST).strftime("%m-%d")
    label = first_cst if first_cst == last_cst else "%s~%s" % (first_cst, last_cst)
    header = ("# %s 五大联赛赛前简报（%s）\n\n"
              "> 数据来源：赛程来自公开接口，概率与伤停修正由本地模型计算；本简报仅做表达整理，不含投注建议。\n\n"
              % (day, label))
    md = header + body.strip() + "\n\n---\n\n**本场次清单**\n\n"
    for game, _item in payloads:
        md += "- %s %s vs %s（北京时间 %s）\n" % (game["league"], game["home"], game["away"], game["startCst"])
    if failed:
        md += "\n**未生成**\n\n" + "\n".join("- %s" % item for item in failed) + "\n"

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
