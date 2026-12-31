#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""足球数据质检 v1 —— 按《足球质检规则细则 v1》执行。

定位：纯脚本、确定性、只读；不调 LLM、不改数据、不重抓。
闸门：P0 前置闸门全过 + R1~R8 全过 → trust=trusted（可推仓库）；任一不过 → 不推，退回。

用法：
  python3 qc/qc_v1.py --seed <lineup_seed.json> --prev <上一版 seed> \
      --avail <availability.json> --brief <briefs/latest.md> --out <目录>

退出码：0 trusted｜1 有规则不过（不推）｜2 前置闸门拦截
"""

import argparse
import collections
import datetime as dt
import glob
import difflib
import json
import math
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request

CST = dt.timezone(dt.timedelta(hours=8))
LEVEL2ZH = {"high": "高", "medium": "中", "low": "低"}
_ZH = {}
GAPS = []  # 缺数据只标注，不补数
CALIBER = []  # 种子队名与 ESPN 口径不一致（只标注，不改数据）


def load_zh():
    """队名中文表（安卓工程 MatchFetcher.kt 导出），用于校验简报队名是否已中文化。"""
    global _ZH
    if _ZH:
        return _ZH
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "teams_zh.json")
    data = {}
    if os.path.exists(path):
        try:
            data = json.load(open(path, encoding="utf-8"))
        except ValueError:
            data = {}
    cn = data.get("cn") or {}
    alias = data.get("alias") or {}
    rev = {}
    for en, zh in cn.items():
        rev.setdefault(zh, en)
    _ZH = {"cn": cn, "rev": rev, "alias": alias, "canonical": set(cn)}
    return _ZH

ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer/{lg}/teams/{tid}/roster"
LEAGUES = {"epl": "eng.1", "laliga": "esp.1", "seriea": "ita.1", "bundesliga": "ger.1", "ligue1": "fra.1"}
WEAK = {"no eligibility", "fitness", "unknown injury", "called up to national team"}
STOP = {"fc", "afc", "cf", "ac", "ss", "ssc", "as", "us", "cd", "rc", "club", "de", "sv",
        "vfl", "vfb", "tsg", "fsv", "calcio", "1"}
ALIAS = {"brighton": "Brighton & Hove Albion", "inter": "Internazionale", "rennes": "Stade Rennais",
         "bayern munich": "FC Bayern Munich", "le havre": "Le Havre AC", "hamburger sv": "Hamburg SV",
         "roma": "AS Roma"}


def now_cst():
    return dt.datetime.now(CST)


def norm_txt(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s).split()


def norm_name(s):
    """人名归一：去重音、去标点、首字母缩写统一成 'a' 形式。"""
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace(".", " ").replace("-", " ").replace("'", "").replace("\u2019", "")
    return [w for w in re.split(r"\s+", s) if w]


def finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


class Rules:
    def __init__(self):
        self.data = {}

    def add(self, rid, name, passed, issues=None, pending=False, note=""):
        self.data[rid] = {"id": rid, "name": name, "pass": bool(passed) and not pending,
                          "pending": pending, "issues": issues or [], "note": note}

    def failed(self):
        return [k for k, v in self.data.items() if not v["pass"] and not v["pending"]]

    def pending_rules(self):
        return [k for k, v in self.data.items() if v["pending"]]


def load_json(path):
    return json.loads(open(path, encoding="utf-8").read())


# ---------------------------------------------------------------- P0 前置闸门

def p0_gate(seed, seed_path, cfg):
    issues = []
    for k in ("version", "items", "meta"):
        if k not in seed:
            issues.append({"gate": "P0-1", "field": k, "actual": "缺失", "expected": "顶层含 version/items/meta"})
    items = seed.get("items")
    if not isinstance(items, list) or not items:
        issues.append({"gate": "P0-1", "field": "items", "actual": str(type(items)), "expected": "非空数组"})
    size = os.path.getsize(seed_path)
    floor, ceil_ = cfg["size_floor"], cfg["size_ceil"]
    if size < floor:
        issues.append({"gate": "P0-2", "field": "size", "actual": "%d B" % size, "expected": ">= %d B" % floor})
    elif size > ceil_:
        issues.append({"gate": "P0-2", "field": "size", "actual": "%d B" % size, "expected": "<= %d B（告警）" % ceil_})
    n = len(items or [])
    if n < cfg["min_items"] or n > cfg["max_items"]:
        issues.append({"gate": "P0-2", "field": "items_count", "actual": str(n),
                       "expected": "%d~%d 条" % (cfg["min_items"], cfg["max_items"])})
    for it in items or []:
        for f in ("team", "attack", "defence", "note"):
            if f not in it:
                issues.append({"gate": "P0-3", "team": it.get("team"), "field": f, "actual": "缺失", "expected": "字段齐全"})
        for f in ("attack", "defence"):
            if f in it and not finite(it[f]):
                issues.append({"gate": "P0-3", "team": it.get("team"), "field": f,
                               "actual": str(it[f]), "expected": "有限数值"})
    return issues


# ---------------------------------------------------------------- 名单（R1）

def build_team_map(avail, cache_dir, log):
    os.makedirs(cache_dir, exist_ok=True)
    """种子没有联赛字段，按 availability 的联赛归属，在对应联赛的 ESPN 队表里定位球队。"""
    path = os.path.join(cache_dir, "team_map.json")
    if os.path.exists(path):
        return load_json(path)
    mapping = {}
    # 优先查固定对照表（tools/data/team_ids.json，源自 ESPN 当前赛季榜单，带排名）；
    # 表里有的队不再走相似度猜测，避免同城/同名球队错配，也保证排名口径一致。
    tpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "team_ids.json")
    tbl = (load_json(tpath).get("bySeedName") or {}) if os.path.exists(tpath) else {}
    for lid, code in LEAGUES.items():
        tf = os.path.join(cache_dir, "teams_%s.json" % lid)
        if not os.path.exists(tf):
            url = "https://site.api.espn.com/apis/site/v2/sports/soccer/%s/teams" % code
            open(tf, "wb").write(urllib.request.urlopen(url, timeout=30).read())
        d = load_json(tf)
        cands = [(t["team"]["id"], t["team"]["name"], norm_txt(t["team"]["name"])) for t in d["sports"][0]["leagues"][0]["teams"]]
        for team in (avail["competitions"].get(lid) or {}):
            hit = tbl.get(team)
            if hit and hit.get("id") and hit.get("league") == lid:
                mapping[team] = {"league": lid, "id": str(hit["id"]), "espn": hit.get("displayName", ""),
                                 "rank": hit.get("rank")}
                continue
            q = norm_txt(ALIAS.get(team.lower(), team))
            best = max(cands, key=lambda c: (len(set(q) & set(c[2])) / max(1, len(set(q) | set(c[2])),
                                                    ), difflib.SequenceMatcher(None, q, c[2]).ratio())
                       if set(q) & set(c[2]) else (0, 0))
            jac = len(set(q) & set(best[2])) / max(1, len(set(q) | set(best[2])))
            if jac < 0.5:
                log.append("队名未能确认：%s（联赛 %s）" % (team, lid))
                continue
            mapping[team] = {"league": lid, "id": best[0], "espn": best[1]}
    json.dump(mapping, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return mapping


def load_roster(team, tm, cache_dir):
    lid, tid = tm["league"], tm["id"]
    p = os.path.join(cache_dir, "roster", "%s_%s.json" % (lid, tid))
    if not os.path.exists(p):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        url = ESPN.format(lg=LEAGUES[lid], tid=tid)
        open(p, "wb").write(urllib.request.urlopen(url, timeout=30).read())
    d = load_json(p)
    out = []
    for a in d.get("athletes") or []:
        out.append({"full": a.get("fullName") or a.get("displayName"),
                    "short": a.get("shortName") or "", "first": a.get("firstName") or "",
                    "last": a.get("lastName") or ""})
    return out


def parse_note_players(note):
    """从 '伤停：A 伤缺；B 停赛' 里取 (球员, 伤情原文)。"""
    body = note.split("：", 1)[1] if "：" in note else note.split(":", 1)[-1]
    out = []
    for seg in re.split(r"[；;]", body):
        seg = seg.strip()
        if not seg:
            continue
        m = re.match(r"^(.*?)\s*(伤缺|停赛|存疑|伤情不明|征召|复出|可出场)$", seg)
        if m:
            out.append((m.group(1).strip(), m.group(2)))
        else:
            out.append((seg, ""))
    return out


def name_sim(ours, entry):
    """名字相似度：缩写↔全名互相包含优先，其次编辑距离，最后姓氏+首字母。"""
    o = norm_name(ours)
    best = 0.0
    composite = " ".join(x for x in (entry.get("first"), entry.get("last")) if x)
    for cand in (entry.get("short"), entry.get("full"), composite):
        c = norm_name(cand)
        if not c or not o:
            continue
        if o == c:
            return 1.0
        if len(o) >= 2 and len(c) >= 2 and o[0] == c[-1] and o[-1] == c[0] \
                and len(o[-1]) > 3:
            return 0.92                      # 名姓倒序（Moussa Ndiaye / N'Diaye Moussa）
        if len(o) == 1 and len(o[0]) > 3 and c[0] == o[0]:
            return 0.88                      # 种子只写名（Silas / Silas Katompa-Mvumpa）
        if set(c) <= set(o) and c[0] == o[0]:
            return 0.95                      # 全名 vs 缩写（Diego López Noguerol / Diego López）
        if set(o) <= set(c) and len(o) == len(c) - 1 and len(o[0]) <= 3:
            return 0.92                      # 缩写 vs 全名（A. Saelemaekers / Alexis Saelemaekers）
        r = difflib.SequenceMatcher(None, " ".join(o), " ".join(c)).ratio()
        if len(o) >= 2 and o[-1] == c[-1] and len(o[-1]) > 3:
            r = max(r, 0.80)
        best = max(best, r)
    return best


def _surname_match(name, entry):
    """跨队归属复核：姓氏必须出现在对方名单条目里（名姓倒序也算）。"""
    o = norm_name(name)
    if not o:
        return False
    tail = o[-1]
    if len(tail) <= 3:
        return False
    for cand in (entry.get("full"), entry.get("short")):
        c = norm_name(cand)
        if c and tail in (c[0], c[-1]):
            return True
    if entry.get("last") and tail in norm_name(entry["last"]):
        return True
    return False


def best_in_roster(name, roster):
    best, entry = 0.0, None
    for a in roster:
        s = name_sim(name, a)
        if s > best:
            best, entry = s, a
    return best, entry


def all_teams(lid, cache_dir):
    tf = os.path.join(cache_dir, "teams_%s.json" % lid)
    if not os.path.exists(tf):
        url = "https://site.api.espn.com/apis/site/v2/sports/soccer/%s/teams" % LEAGUES[lid]
        open(tf, "wb").write(urllib.request.urlopen(url, timeout=30).read())
    d = load_json(tf)
    return [(t["team"]["id"], t["team"]["name"]) for t in d["sports"][0]["leagues"][0]["teams"]]


def global_index(cache_dir, log):
    """全联盟 96 队名单索引，用于判断“这人到底属于哪队”。首次运行会拉一遍，之后走缓存。"""
    path = os.path.join(cache_dir, "roster_all_index.json")
    if os.path.exists(path):
        return load_json(path)
    idx, missing = [], []
    for lid in LEAGUES:
        for tid, name in all_teams(lid, cache_dir):
            p = os.path.join(cache_dir, "roster_all", "%s_%s.json" % (lid, tid))
            if not os.path.exists(p):
                try:
                    url = ESPN.format(lg=LEAGUES[lid], tid=tid)
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    open(p, "wb").write(urllib.request.urlopen(url, timeout=30).read())
                except Exception as exc:  # noqa: BLE001
                    missing.append("%s:%s" % (name, str(exc)[:30]))
                    continue
            d = load_json(p)
            for a in d.get("athletes") or []:
                idx.append({"team": name, "league": lid,
                            "short": a.get("shortName") or "", "full": a.get("fullName") or "",
                            "first": a.get("firstName") or "", "last": a.get("lastName") or ""})
    json.dump(idx, open(path, "w", encoding="utf-8"), ensure_ascii=False)
    if missing:
        log.append("名单索引跳过 %d 队：%s" % (len(missing), ",".join(missing[:3])))
    return idx


def espn_search(name, cache_dir):
    """ESPN 搜索作为第二来源：返回 (显示名, 所属球队文本) 列表。

    先按原名搜；缩写名（E. Koffi Vinette）搜不到时，退到「后两段」「末段」再试。
    """
    cache = os.path.join(cache_dir, "search_cache.json")
    store = load_json(cache) if os.path.exists(cache) else {}
    if name in store:
        return store[name]
    toks = norm_name(name)
    variants = [name]
    if len(toks) >= 3:
        variants.append(" ".join(toks[-2:]))
    if len(toks) >= 2:
        variants.append(toks[-1])
    out = []
    for v in variants:
        url = "https://site.web.api.espn.com/apis/search/v2?query=%s&limit=5&type=player" % urllib.parse.quote(v)
        try:
            d = json.loads(urllib.request.urlopen(url, timeout=25).read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for r in d.get("results") or []:
            for it in r.get("contents") or []:
                pair = [it.get("displayName") or "", it.get("subtitle") or ""]
                if pair not in out:
                    out.append(pair)
        if out:
            break
    store[name] = out
    json.dump(store, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
    return out


def _club_like(sub, espn_name):
    """ESPN 搜索里的所属队文本，是否就是本队（容忍 FC/SV 之类前后缀）。"""
    a, b = set(norm_txt(sub)), set(norm_txt(espn_name))
    if not a or not b:
        return False
    if a <= b or b <= a:
        return True
    return len(a & b) / len(a | b) >= 0.5


def _is_club(sub):
    s = str(sub or "")
    if not s or re.search(r"\bU(19|20|21|23)\b|Women|National", s):
        return False
    return True


def espn_athlete_confirm(name, club, lid, cache_dir):
    """第三道核对：用 ESPN 球员页确认（名/姓 + 所属队），专治昵称与名单漏列。

    ESPN 名单里常出现 'Cala'（真名 Álex Calatrava）、或球员未进 squad 列表，
    但球员主页的 firstName/lastName 与 team 是权威的，可作第二来源。
    """
    cache = os.path.join(cache_dir, "athlete_cache.json")
    store = load_json(cache) if os.path.exists(cache) else {}
    key = "%s|%s" % (name, club)
    if key in store:
        v = store[key]
        return v[0], v[1], v[2]
    ours = set(norm_name(name))
    out = (False, "", "")
    for disp, sub in espn_search(name, cache_dir):
        # 搜索项的 subtitle 常是国家队/赛事，不能据此否掉；以球员主页的 team 为准
        pid = _player_id_via_search(disp)
        if not pid:
            continue
        try:
            url = "https://site.api.espn.com/apis/common/v3/sports/soccer/%s/athletes/%s" % (LEAGUES[lid], pid)
            a = json.loads(urllib.request.urlopen(url, timeout=25).read().decode("utf-8"))["athlete"]
        except Exception:  # noqa: BLE001
            continue
        toks = set(norm_name(a.get("firstName") or "")) | set(norm_name(a.get("lastName") or "")) | set(norm_name(a.get("fullName") or ""))
        team = (a.get("team") or {}).get("displayName") or ""
        surname_ok = bool(ours) and bool(norm_name(a.get("lastName") or "")) and norm_name(a["lastName"])[-1] in ours
        if _club_like(team, club) and (toks <= ours or surname_ok or len(ours & toks) >= 2):
            out = (True, a.get("fullName") or disp, team)
            break
    store[key] = list(out)
    json.dump(store, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
    return out


def _player_id_via_search(disp):
    url = "https://site.web.api.espn.com/apis/search/v2?query=%s&limit=6&type=player" % urllib.parse.quote(disp)
    try:
        d = json.loads(urllib.request.urlopen(url, timeout=25).read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    for r in d.get("results") or []:
        for it in r.get("contents") or []:
            web = (it.get("link") or {}).get("web") or ""
            name_ = it.get("displayName") or ""
            if "/soccer/player/_/id/" in web and norm_name(name_) == norm_name(disp):
                return web.rstrip("/").split("/")[-2]
    return None


def _r1_exempt(cfg, team, player):
    """单人溯源豁免：源站确有该行、但 ESPN 名单口径无法确认归属时使用。
    与 R7 豁免同口径：必须带原文摘录 + 回源时间，按「日期+队+球员」生效，跨日自动失效。"""
    if not cfg or not player:
        return None
    vdate = str((cfg.get("_seed_version") or ""))[:8]
    for ex in cfg.get("r1_exempt") or []:
        exdate = str(ex.get("date") or "").replace("-", "")
        if vdate and exdate and exdate != vdate:
            continue
        if ex.get("team") == team and norm_name(ex.get("player")) == norm_name(player) \
                and ex.get("quote") and ex.get("checked_at"):
            return ex
    return None


def r1_roster(seed, avail, mapping, cache_dir, rule, log=None, cfg=None):
    issues, pending = [], 0
    verified = []
    exempted = []
    log = log if log is not None else []
    items = seed.get("items") or []
    rosters, unmapped, unreachable = {}, [], []
    for it in items:
        team = it["team"]
        tm = mapping.get(team)
        if not tm:
            unmapped.append(team)
            continue
        try:
            rosters[team] = load_roster(team, tm, cache_dir)
        except Exception as exc:  # noqa: BLE001
            unreachable.append("%s(%s)" % (team, str(exc)[:40]))
    for t in unmapped:
        issues.append({"team": t, "player": "*", "field": "team", "actual": t,
                       "expected": "ESPN roster 可定位", "cause": "名单源缺失"})
    for t in unreachable:
        pending += 1
        issues.append({"team": t.split("(")[0], "player": "*", "field": "roster", "actual": t,
                       "expected": "可拉取 ESPN roster", "cause": "名单源不可达"})

    idx = global_index(cache_dir, log)
    checked = 0
    for it in items:
        team = it["team"]
        if team not in rosters:
            continue
        for name, injury in parse_note_players(it.get("note") or ""):
            if not name:
                continue
            checked += 1
            score, entry = best_in_roster(name, rosters[team])
            if score >= 0.78:
                continue
            # 本队名单里没有：查全联盟 96 队，再查 ESPN 搜索作为第二来源
            other_club = None
            for e in idx:
                if e["team"] == mapping[team]["espn"]:
                    continue
                # 跨队归属必须姓氏对得上，避免「同名单字/同姓不同人」被误判到他队
                if name_sim(name, e) >= 0.85 and _surname_match(name, e):
                    other_club = e["team"]
                    break
            if other_club:
                ex = _r1_exempt(cfg, team, name)
                if ex:
                    exempted.append((team, name, ex))
                    continue
                issues.append({"team": team, "player": name, "field": "team",
                               "actual": "%s（实际在 %s 名单内）" % (team, other_club),
                               "expected": "%s 名单内" % mapping[team]["espn"],
                               "cause": "源站脏数据/抽取错配"})
                continue
            ok, full, club = espn_athlete_confirm(name, mapping[team]["espn"], mapping[team]["league"], cache_dir)
            if ok:
                verified.append((team, name, full, club))
                continue
            hits = espn_search(name, cache_dir)
            ours = set(norm_name(name))
            same_person = lambda disp: (name_sim(name, {"short": disp, "full": disp}) >= 0.70
                                        or bool(ours & set(norm_name(disp)[-1:]))
                                        or (norm_name(disp) and norm_name(disp)[-1] in ours))
            for disp, sub in hits:
                if same_person(disp) and _club_like(sub, mapping[team]["espn"]):
                    verified.append((team, name, disp, sub))
                    break
            else:
                for disp, sub in hits:
                    if same_person(disp) and sub and _is_club(sub) and not _club_like(sub, mapping[team]["espn"]):
                        ex = _r1_exempt(cfg, team, name)
                        if ex:
                            exempted.append((team, name, ex))
                            break
                        issues.append({"team": team, "player": name, "field": "team",
                                       "actual": "%s（ESPN 显示属 %s）" % (team, sub),
                                       "expected": "%s 名单内" % mapping[team]["espn"],
                                       "cause": "源站脏数据/抽取错配"})
                        break
                else:
                    pending += 1
                    issues.append({"team": team, "player": name, "field": "team",
                                   "actual": "本队名单未找到（最佳 %.2f）" % score,
                                   "expected": "%s 名单内，或双源确认" % mapping[team]["espn"],
                                   "cause": "单源不可证，待双源核实"})
    note = "ESPN 公开 roster 逐名核对（%d 名），其中 %d 名经 ESPN 搜索二次确认；查不到且无线索的标待核" % (checked, len(verified))
    if exempted:
        note += "；单人溯源豁免 %d 名（%s）" % (
            len(exempted), "、".join("%s %s" % (t, p) for t, p, _ in exempted))
    rule.add("R1", "名单归属一致", not any(i["cause"] in ("源站脏数据/抽取错配", "名单源缺失") for i in issues),
             issues, pending=bool(pending), note=note)


# ---------------------------------------------------------------- R2 弱信号

def r2_weak(seed, avail, cfg, rule):
    issues = []
    for comp in avail["competitions"].values():
        for team, body in comp.items():
            for p in body.get("players") or []:
                st = str(p.get("status") or "").strip().lower()
                raw = str(p.get("note") or "").lower()
                weak_hit = st in {w.replace(" ", "") for w in WEAK} or st in WEAK or st in cfg["weak_raw"]
                label_hit = any(w in raw for w in cfg["weak_labels"])
                if not (weak_hit or label_hit):
                    continue
                imp = (p.get("attackImpact") or 0) + (p.get("defenseImpact") or 0)
                if imp != 0:
                    issues.append({"team": team, "player": p.get("name"), "field": "attack/defence",
                                   "actual": "弱信号条目影响了乘数 %.3f" % imp,
                                   "expected": "弱信号不进乘数，只留备注", "cause": "规则口径错误"})
    rule.add("R2", "弱信号不计权", not issues, issues,
             note="四类弱信号：No Eligibility / Fitness / Unknown Injury / Called Up To National Team")


# ---------------------------------------------------------------- R3 条目完整

def r3_completeness(seed, avail, rule, obs):
    issues = []
    players_by_team = {t: v.get("players") or [] for comp in avail["competitions"].values() for t, v in comp.items()}
    for it in seed.get("items") or []:
        team, note = it["team"], it.get("note") or ""
        listed = parse_note_players(note)
        for name, _ in listed:
            if not name:
                issues.append({"team": team, "player": "(空)", "field": "player", "actual": "空",
                               "expected": "球员名非空", "cause": "抽取解析错位"})
        for p in players_by_team.get(team, []):
            for f in ("name", "status"):
                if not str(p.get(f) or "").strip():
                    issues.append({"team": team, "player": p.get("name"), "field": f, "actual": "空",
                                   "expected": "非空", "cause": "结构缺失"})
            if not str(p.get("note") or "").strip():
                issues.append({"team": team, "player": p.get("name"), "field": "position",
                               "actual": "空", "expected": "位置非空", "cause": "结构缺失"})
        # 串行：一个名字里混进第二个人名（出现多个“姓 首字母.”模式）
        for name, _ in listed:
            if len(re.findall(r"\b[A-ZÀ-Þ]\.", name)) > 1:
                issues.append({"team": team, "player": name, "field": "player", "actual": name,
                               "expected": "单个球员", "cause": "相邻行串行"})
        # 备注列出的球员必须在源条目里存在；源条目里没进备注的只做观察，不判不过
        src_names = {tuple(norm_name(p.get("name"))): p for p in players_by_team.get(team, [])}
        for name, _ in listed:
            if tuple(norm_name(name)) not in src_names:
                issues.append({"team": team, "player": name, "field": "team",
                               "actual": "备注有、源条目无", "expected": "一一对应", "cause": "抽取错配"})
        missing = [p["name"] for p in players_by_team.get(team, [])
                   if tuple(norm_name(p["name"])) not in {tuple(norm_name(n)) for n, _ in listed}]
        if missing:
            obs.setdefault("note_missing", []).append({"team": team, "players": missing})
    rule.add("R3", "条目完整、无串扰", not issues, issues,
             note="判定按细则：四项非空、无相邻行串行、备注与源条目一一对应；备注未列全仅记观察项")


# ---------------------------------------------------------------- R4 乘数

def r4_multiplier(seed, avail, cfg, rule):
    issues = []
    am, dm = cfg["attack_range"], cfg["defence_range"]
    w = cfg["status_weights"]
    players_by_team = {t: v.get("players") or [] for comp in avail["competitions"].values() for t, v in comp.items()}
    for it in seed.get("items") or []:
        team = it["team"]
        for field, rng in (("attack", am), ("defence", dm)):
            v = it.get(field)
            if not finite(v):
                continue
            if not (rng[0] <= v <= rng[1]):
                issues.append({"team": team, "field": field, "actual": "%.3f" % v,
                               "expected": "[%.2f, %.2f]" % (rng[0], rng[1]), "cause": "越界未截断"})
        # 按 位置×重要性×状态权重 重算
        pa = 1.0 + sum((p.get("attackImpact") or 0) * float(w.get(str(p.get("status")), 0))
                       for p in players_by_team.get(team, []))
        pd = 1.0 + sum((p.get("defenseImpact") or 0) * float(w.get(str(p.get("status")), 0))
                       for p in players_by_team.get(team, []))
        for field, calc, rng in (("attack", pa, am), ("defence", pd, dm)):
            calc = min(max(calc, rng[0]), rng[1])
            if abs(calc - float(it.get(field) or 0)) > 0.005:
                issues.append({"team": team, "field": field, "actual": "%.3f" % float(it.get(field) or 0),
                               "expected": "重算 %.3f" % calc, "cause": "计算错误"})
    rule.add("R4", "乘数数值合法", not issues, issues,
             note="区间 + 按球员明细重算（容差 0.005）")


# ---------------------------------------------------------------- R5 去重

def r5_dupes(avail, rule):
    issues = []
    for comp in avail["competitions"].values():
        for team, body in comp.items():
            seen = collections.defaultdict(list)
            for p in body.get("players") or []:
                seen[tuple(norm_name(p.get("name")))].append(p.get("status"))
            for name, sts in seen.items():
                if len(sts) > 1:
                    issues.append({"team": team, "player": " ".join(name), "field": "status",
                                   "actual": "重复 %d 次：%s" % (len(sts), ",".join(map(str, sts))),
                                   "expected": "单人一条", "cause": "抽取重复/解析串行"})
                vals = {str(s).lower() for s in sts}
                if vals & {"out", "suspended"} and vals & {"available", "returning"}:
                    issues.append({"team": team, "player": " ".join(name), "field": "status",
                                   "actual": "互斥状态并存：" + ",".join(sorted(vals)),
                                   "expected": "不互斥", "cause": "状态冲突"})
    rule.add("R5", "去重、去冲突", not issues, issues)


# ---------------------------------------------------------------- R6 三方一致

def r6_version(seed, prev, remote, rule):
    issues = []
    sv, pv, rv = seed.get("version"), (prev or {}).get("version"), (remote or {}).get("version")
    if pv is not None and not isinstance(sv, int):
        issues.append({"field": "version", "actual": str(sv), "expected": "整数版本号", "cause": "版本格式"})
    if pv is not None and isinstance(sv, int) and isinstance(pv, int) and sv < pv:
        issues.append({"field": "version", "actual": str(sv), "expected": ">= %d（不回退）" % pv, "cause": "版本回退"})
    if remote is not None and remote != seed:
        # 远端处于「上一版」是正常状态（本版还没入库）；只有远端既不是本版也不是上一版，
        # 才说明仓库被人抢先改成了第三个版本，这时才报同步错误。
        if not (prev is not None and remote == prev):
            diffs = [k for k in ("version", "items") if remote.get(k) != seed.get(k)]
            if diffs:
                issues.append({"field": ",".join(diffs), "actual": "远端既非本版也非上一版（v%s）" % rv,
                               "expected": "远端 == 本版 或 == 上一版", "cause": "版本同步错误"})
    # 版本号 ↔ updatedAt 对账：version=YYYYMMDDNN，日期段须与 updatedAt 的 CST 日期一致
    upd = str(seed.get("updatedAt") or "")
    m = re.match(r"^(\d{4})(\d{2})(\d{2})\d{2}$", str(sv or ""))
    if m and upd:
        d = dt.datetime.fromisoformat(upd.replace("Z", "+00:00")).astimezone(CST)
        if (d.year, d.month, d.day) != tuple(int(x) for x in m.groups()):
            issues.append({"field": "updatedAt", "actual": upd, "expected": "与版本号 %s 同日" % sv,
                           "cause": "版本同步错误"})
    rule.add("R6", "版本三方一致、单调不回退", not issues, issues,
             note="本地/上一版/远端三处比对，version 与 updatedAt 对账")


# ---------------------------------------------------------------- R7 差异可解释

def _r7_waiver(cfg, version, team, field):
    """溯源豁免：必须带证据（原文摘录 + 回源时间），按「日期+队+字段」生效，
    同日多次重跑（version 末两位变化）不必重批，跨日自动失效。"""
    vdate = str(version)[:8]
    for ex in cfg.get("r7_waivers") or []:
        exdate = str(ex.get("date") or "").replace("-", "")
        if ex.get("version"):  # 兼容只写 version 的老条目
            exdate = exdate or str(ex["version"])[:8]
        if exdate != vdate:
            continue
        if ex.get("team") == team and ex.get("field") == field and ex.get("quote") and ex.get("checked_at"):
            return ex
    return None


def r7_diff(seed, prev, cfg, rule):
    issues, waived = [], []
    if not prev:
        rule.add("R7", "差异可解释", False, [], pending=True, note="缺上一版，无法 diff")
        return
    cur = {i["team"]: i for i in seed.get("items") or []}
    old = {i["team"]: i for i in (prev.get("items") or [])}
    added = sorted(set(cur) - set(old))
    removed = sorted(set(old) - set(cur))
    if len(added) + len(removed) > cfg["diff_team_limit"]:
        issues.append({"team": ",".join((added + removed)[:5]), "field": "teams",
                       "actual": "新增 %d / 消失 %d" % (len(added), len(removed)),
                       "expected": "<= %d 队" % cfg["diff_team_limit"], "cause": "抓取错误/解析串行"})
    for t in sorted(set(cur) & set(old)):
        for f in ("attack", "defence"):
            a, b = float(old[t].get(f) or 0), float(cur[t].get(f) or 0)
            if abs(a - b) > cfg["diff_impact_limit"]:
                issue = {"team": t, "field": f, "actual": "%.3f → %.3f（Δ%.3f）" % (a, b, b - a),
                         "expected": "|Δ| <= %.2f" % cfg["diff_impact_limit"],
                         "cause": "超阈值需回溯源站"}
                w = _r7_waiver(cfg, seed.get("version"), t, f)
                if w:
                    issue["waived"] = "已溯源：%s（%s，%s）" % (w["quote"], w.get("source", ""), w["checked_at"])
                    waived.append(issue)
                else:
                    issues.append(issue)
    changed = sum(1 for t in set(cur) & set(old)
                  if (cur[t].get("attack"), cur[t].get("defence"), cur[t].get("note"))
                  != (old[t].get("attack"), old[t].get("defence"), old[t].get("note")))
    note = "对比 %s：新增 %d、消失 %d、变动 %d" % (prev.get("version"), len(added), len(removed), changed)
    if waived:
        note += "；溯源豁免 %d 条：%s" % (len(waived), "；".join(
            "%s·%s %s" % (w["team"], w["field"], w["waived"]) for w in waived))
    rule.add("R7", "差异可解释", not issues, issues, note=note)


# ---------------------------------------------------------------- R8 简报

_CUP_TEAM_CACHE = {}


def cup_teams(cfg):
    """杯赛队伍名单：杯赛不进伤停 seed，队名只能从杯赛模型里取，否则 R8 会误判成「队名不可识别」。"""
    if "v" in _CUP_TEAM_CACHE:
        return _CUP_TEAM_CACHE["v"]
    out = set()
    d = cfg.get("cup_model_dir")
    for f in cfg.get("cup_team_files") or []:
        path = os.path.join(d, f) if d else ""
        if path and os.path.exists(path):
            try:
                out |= set(load_json(path).get("teams") or {})
            except Exception:  # noqa: BLE001
                continue
    _CUP_TEAM_CACHE["v"] = out
    return out


def team_known(name, known):
    """队名可比对：先全等，再容忍 AFC/FC/CF 这类前后缀（AFC Bournemouth = Bournemouth）。"""
    if name in known:
        return True
    n = re.sub(r"^(AFC|FC|CF|SC|AS|AC|SV|VfB|VfL|1\.)\s+", "", name).strip()
    if n in known:
        return True
    for k in known:
        if len(k) >= 4 and (name.endswith(" " + k) or k.endswith(" " + name)) and abs(len(k) - len(name)) <= 6:
            return True
    return False


def r8_brief(brief_path, seed, cfg, rule):
    """R8：简报场次与赛程一致、概率和、无占位。

    brief_path 可以是单个文件，也可以是简报目录——杯赛简报常常提前一周写好，
    只查 latest.md 会漏掉它们，所以目录模式下逐份查。
    """
    if not brief_path or not os.path.exists(brief_path):
        rule.add("R8", "简报场次与赛程一致", True, [],
                 note="今日无简报（本侧不产简报），R8 不适用；存在简报时照常全查")
        return
    if os.path.isdir(brief_path):
        skip = [s.lower() for s in cfg.get("brief_skip_patterns") or []]
        # 只查今天及以后日期的简报：简报已不生产，目录里留着的过期旧简报不该反复拦住推送
        today_s = now_cst().strftime("%Y-%m-%d")
        upd = (seed.get("updatedAt") or "")[:19]
        try:
            seed_ts = dt.datetime.strptime(upd, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
        except ValueError:
            seed_ts = 0
        def _fresh(f):
            mm = re.match(r"(\d{4}-\d{2}-\d{2})", os.path.basename(f))
            if mm and mm.group(1) < today_s:
                return False
            # 生成时间早于本版种子的简报属于过期产物（用旧种子算的），不作为校验对象
            return os.path.getmtime(f) >= seed_ts
        files = [f for f in sorted(glob.glob(os.path.join(brief_path, "*.md")))
                 if _fresh(f) and not any(s in os.path.basename(f).lower() for s in skip)]
        skipped = [os.path.basename(f) for f in sorted(glob.glob(os.path.join(brief_path, "*.md")))
                   if any(s in os.path.basename(f).lower() for s in skip)]
        if not files:
            rule.add("R8", "简报场次与赛程一致", True, [],
                     note="今日无简报（本侧不产简报），R8 不适用；目录里只有过期旧简报")
            return
        ok_all, issues, notes, total = True, [], [], 0
        for f in files:
            sub = Rules()
            r8_one(f, seed, cfg, sub)
            got = sub.data["R8"]
            total += len(re.findall(r"^##\s+.+?vs", open(f, encoding="utf-8").read(), re.M))
            if not got["pass"]:
                ok_all = False
                for i in got["issues"]:
                    i["file"] = os.path.basename(f)
                issues.extend(got["issues"])
            notes.append("%s %s" % (os.path.basename(f), got["note"]))
        rule.add("R8", "简报场次与赛程一致", ok_all, issues,
                 note="%d 份简报 / %d 场；%s%s" % (len(files), total, "；".join(notes),
                                                 ("；跳过样例：%s" % ",".join(skipped)) if skipped else ""))
        return
    return r8_one(brief_path, seed, cfg, rule)


def r8_one(brief_path, seed, cfg, rule):
    issues = []
    text = open(brief_path, encoding="utf-8").read()
    matches = re.findall(r"^##\s+(.+?)\s+vs\s+(.+?)（(.+?)，北京时间\s*(\d{2})-(\d{2})\s+(\d{2}:\d{2})）", text, re.M)
    if not matches:
        issues.append({"field": "matches", "actual": "解析不到场次", "expected": "至少 1 场", "cause": "文本抽取错误"})
    today = now_cst()
    known = set(cfg["known_teams"]) | cup_teams(cfg)
    # 新版骨架（结论前置 + 四句照抄）自描述：只有含「模型结论：」的简报才按新规则校验，
    # 历史简报保持原口径，避免回溯性报错。
    strict = ("领先次选" in text and "pt，置信度" in text)
    rev_zh = load_zh()["rev"]
    known |= set(rev_zh)  # 中文化后的简报按中文队名比对
    for home, away, league, mm, dd, hhmm in matches:
        for t in (home.strip(), away.strip()):
            seed_teams = {i["team"] for i in seed.get("items") or []}
            if not team_known(t, known) and not team_known(t, seed_teams):
                issues.append({"team": t, "field": "team", "actual": t, "expected": "可识别队名", "cause": "队名不可识别"})
            if strict and rev_zh and re.search(r"[A-Za-z]", t) and t not in rev_zh:
                issues.append({"team": t, "field": "team_zh", "actual": t, "expected": "中文队名", "cause": "队名未中文化"})
        try:
            kd = dt.datetime(today.year, int(mm), int(dd), int(hhmm[:2]), int(hhmm[3:]), tzinfo=CST)
        except ValueError:
            issues.append({"field": "kickoff", "actual": "%s-%s %s" % (mm, dd, hhmm), "expected": "合法时间", "cause": "赛程抓取错误"})
            continue
        is_cup = any(k.lower() in league.lower() for k in cfg.get("cup_keywords") or [])
        win = cfg.get("cup_window_days", cfg["brief_window_days"]) if is_cup else cfg["brief_window_days"]
        if (kd.date() - today.date()).days > win or (kd.date() - today.date()).days < 0:
            issues.append({"field": "kickoff", "actual": str(kd.date()), "expected": "未来 %d 天内（%s）" % (win, "杯赛" if is_cup else "联赛"),
                           "cause": "赛程抓取错误"})
    blocks = re.split(r"^##\s+", text, flags=re.M)[1:]
    for blk in blocks:
        title = blk.splitlines()[0]
        vals = []
        for key in ("主胜", "平局", "客胜"):
            # 允许「主胜，概率为 42.7%」这类换写法：键与数字之间最多隔 12 个非数字字符
            m = re.search(key + r"[^%\d]{0,12}([\d.]+)%", blk)
            vals.append(float(m.group(1)) if m else None)
        if None in vals:
            issues.append({"field": "prob", "actual": "缺 " + "/".join(k for k, v in zip(("主胜", "平局", "客胜"), vals) if v is None),
                           "expected": "三项齐全", "cause": "文本抽取错误", "team": title[:40]})
            continue
        s = sum(vals)
        if abs(s - 100) > cfg["prob_sum_tol"]:
            issues.append({"field": "prob", "actual": "合计 %.1f%%" % s, "expected": "100%% ±%d" % cfg["prob_sum_tol"],
                           "cause": "文本抽取错误", "team": title[:40]})
        if not strict:
            continue
        # 文案骨架：结论前置 / 首推比分与方向一致 / 领先 pt / 置信级 / 伤停幅度
        gap_hit = re.search(r"本场缺口：(.+?)。", blk)
        if gap_hit:
            GAPS.append({"match": title[:40], "gap": gap_hit.group(1).strip()})
        lines = [ln.strip() for ln in blk.splitlines()[1:] if ln.strip()]
        first = lines[0] if lines else ""
        vm = re.match(r"^模型结论：(.+?)\s*([\d.]+)%（[^）]*），领先次选(.+?)\s*([\d.]+)pt，置信度(.+?)（分\s*(\d+)）", first)
        if not vm:
            issues.append({"field": "skeleton", "actual": first[:40] or "空", "expected": "首句「模型结论：方向 x%（其余两项概率），领先次选 Y npt，置信度 级（分 N）」",
                           "cause": "文案格式不符", "team": title[:40]})
            continue
        fav_label, fav_p, second, margin, level, score = vm.groups()
        prob_of = {"主胜": vals[0], "平局": vals[1], "客胜": vals[2]}
        exp_p = prob_of.get(fav_label)
        if exp_p is None:
            issues.append({"field": "direction", "actual": fav_label, "expected": "主胜/平局/客胜",
                           "cause": "文案格式不符", "team": title[:40]})
        elif abs(float(fav_p) - exp_p) > 0.05:
            issues.append({"field": "direction", "actual": "%s %.1f%%" % (fav_label, float(fav_p)),
                           "expected": "与三项概率一致（%.1f%%）" % exp_p,
                           "cause": "结论与概率不一致", "team": title[:40]})
        others = sorted([v for k, v in prob_of.items() if k != fav_label], reverse=True)
        if others and abs(float(margin) - (float(fav_p) - others[0])) > 0.6:
            issues.append({"field": "margin", "actual": "%.1fpt" % float(margin),
                           "expected": "%.1fpt" % (float(fav_p) - others[0]),
                           "cause": "领先差与概率不符", "team": title[:40]})
        need = "high" if float(score) >= 80 else ("medium" if float(score) >= 60 else "low")
        if level != LEVEL2ZH[need]:
            issues.append({"field": "confidence", "actual": "%s（分 %s）" % (level, score),
                           "expected": "置信级应为「%s」（分 %s）" % (LEVEL2ZH[need], score),
                           "cause": "置信级与分数不符", "team": title[:40]})
        sm = re.search(r"首推比分\s*(\d+)-(\d+)（([\d.]+)%）", blk)
        if not sm:
            issues.append({"field": "scoreline", "actual": "无首推比分", "expected": "首推比分 H-A（x%）",
                           "cause": "文案格式不符", "team": title[:40]})
        else:
            h, a = int(sm.group(1)), int(sm.group(2))
            actual_dir = "主胜" if h > a else ("客胜" if a > h else "平局")
            if actual_dir != fav_label:
                issues.append({"field": "scoreline", "actual": "%d-%d（%s）" % (h, a, actual_dir),
                               "expected": "与结论方向一致（%s）" % fav_label,
                               "cause": "首推比分与方向矛盾", "team": title[:40]})
        seed_map = {}
        for it in seed.get("items") or []:
            nm_seed = it["team"]
            seed_map[nm_seed] = it
            canon = (load_zh()["alias"].get(nm_seed) or nm_seed)
            seed_map.setdefault(canon, it)
        pair = re.match(r"^([^（(]+)", title)
        names = [x.strip() for x in re.split(r"\s+vs\s+|\s+对\s+", (pair.group(1) if pair else title)) if x.strip()]
        sides = [(rev_zh.get(n) or "", "主" if i == 0 else "客") for i, n in enumerate(names[:2])]
        # 伤停行按「；」切段；每段以队名开头，段内分别抓进攻、防守（防守/失球预期）幅度。
        # 队名与标签之间隔着逗号和上一项说明，不能用「队名+标签」连续正则，否则第二段标签匹配不到队名。
        # 只在伤停行内切段，避免被结论/背离行里的分号打乱段边界。
        mentioned = set()
        inj_line = next((ln for ln in blk.splitlines() if ln.startswith("伤停：")), "")
        for seg in re.split(r"[；;]", inj_line):
            seg = re.sub(r"^[^：:]{0,6}[：:]", "", seg.strip())
            tm_cn = next((n for n in names if seg.startswith(n)), None)
            if not tm_cn:
                continue
            en = rev_zh.get(tm_cn) or ""
            it = seed_map.get(en)
            if not it:
                continue
            ma = re.search(r"进攻\s+([+-][\d.]+)%", seg)
            if ma:
                mentioned.add(en)
                exp = (float(it.get("attack") or 1.0) - 1) * 100
                if abs(float(ma.group(1)) - exp) > 0.6:
                    issues.append({"team": tm_cn, "field": "injury_attack", "actual": "%+.1f%%" % float(ma.group(1)),
                                   "expected": "%+.1f%%" % exp, "cause": "伤停幅度与种子不符"})
            md = re.search(r"(?:防守|失球预期)\s+([+-][\d.]+)%", seg)
            if md:
                mentioned.add(en)
                exp = (float(it.get("defence") or 1.0) - 1) * 100
                if abs(float(md.group(1)) - exp) > 0.6:
                    issues.append({"team": tm_cn, "field": "injury_defence", "actual": "%+.1f%%" % float(md.group(1)),
                                   "expected": "%+.1f%%" % exp, "cause": "伤停幅度与种子不符"})
        # 种子里有实质伤停、简报却整队没提 → 简报多半是按旧种子生成的，直接拦
        for name_en, side in sides:
            it = seed_map.get(name_en)
            if not it or name_en in mentioned:
                continue
            if it.get("team") != name_en:
                continue  # 种子名与 ESPN 名不一致：属种子口径问题，记缺口不判简报
            if abs(float(it.get("attack") or 1.0) - 1) > 0.005 or abs(float(it.get("defence") or 1.0) - 1) > 0.005:
                issues.append({"team": name_en, "field": "injury_missing", "actual": "伤停行未提及",
                               "expected": "种子有伤停（进攻 %+.1f%%／防守 %+.1f%%）" % (
                                   (float(it.get("attack") or 1.0) - 1) * 100, (float(it.get("defence") or 1.0) - 1) * 100),
                               "cause": "伤停漏写（疑似旧种子生成的简报）"})
    for kw in ("示例", "占位", "TODO", "xxx"):
        if kw.lower() in text.lower():
            issues.append({"field": "placeholder", "actual": kw, "expected": "无占位文本", "cause": "模板残留"})
    rule.add("R8", "简报场次与赛程一致", not issues, issues, note="%d 场；概率和容差 ±%dpt" % (len(matches), cfg["prob_sum_tol"]))


# ---------------------------------------------------------------- 输出

def main(argv=None):
    ap = argparse.ArgumentParser(description="足球数据质检 v1")
    ap.add_argument("--seed", required=True)
    ap.add_argument("--prev", default=None)
    ap.add_argument("--avail", required=True)
    ap.add_argument("--brief", default=None)
    ap.add_argument("--remote", default=None, help="远端 seed json（不传则跳过三方比对）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache"))
    args = ap.parse_args(argv)
    GAPS.clear()
    del CALIBER[:]

    cfg = load_json(os.path.join(os.path.dirname(os.path.abspath(__file__)), "qc_config.json"))
    seed = load_json(args.seed)
    prev = load_json(args.prev) if args.prev and os.path.exists(args.prev) else None
    avail = load_json(args.avail)
    remote = load_json(args.remote) if args.remote and os.path.exists(args.remote) else None

    log = []
    gate = p0_gate(seed, args.seed, cfg)
    rules = Rules()
    obs = {}
    if gate:
        report = {"trust": "failed", "seedVersion": seed.get("version"),
                  "checkedAt": now_cst().isoformat(timespec="seconds"), "gate": gate,
                  "rules": [], "summary": {"total": 0, "passed": 0, "failed": len({g['gate'] for g in gate}),
                                           "issueCount": len(gate)}}
    else:
        mapping = build_team_map(avail, args.cache, log)
        cfg["_seed_version"] = seed.get("version")
        r1_roster(seed, avail, mapping, args.cache, rules, log, cfg)
        r2_weak(seed, avail, cfg, rules)
        r3_completeness(seed, avail, rules, obs)
        r4_multiplier(seed, avail, cfg, rules)
        r5_dupes(avail, rules)
        r6_version(seed, prev, remote, rules)
        r7_diff(seed, prev, cfg, rules)
        zhmap = load_zh()
        seen_cal = set()
        for it in seed.get("items") or []:
            nm_seed = it["team"]
            if nm_seed in zhmap["canonical"] or nm_seed in zhmap["alias"]:
                continue  # 命中 cn 表或 alias 都能被 App 解析成中文并参与匹配
            if nm_seed in seen_cal:
                continue
            seen_cal.add(nm_seed)
            CALIBER.append({"team": nm_seed,
                            "issue": "种子队名不在 ESPN 队名表内（ESPN 用短名），模型按 ESPN 名精确匹配 availability，该条伤停很可能未生效"})
        r8_brief(args.brief, seed, cfg, rules)
        bad = rules.failed()
        pend = rules.pending_rules()
        trust = "trusted" if not bad and not pend else ("failed" if bad else "flagged")
        report = {"trust": trust, "seedVersion": seed.get("version"),
                  "checkedAt": now_cst().isoformat(timespec="seconds"),
                  "rules": [rules.data[k] for k in sorted(rules.data)],
                  "observations": obs, "log": log,
                  "gaps": GAPS,
                  "seedGaps": CALIBER,
                  "summary": {"total": len(rules.data), "passed": sum(1 for v in rules.data.values() if v["pass"]),
                              "failed": len(bad), "pending": len(pend),
                              "issueCount": sum(len(v["issues"]) for v in rules.data.values())}}

    os.makedirs(args.out, exist_ok=True)
    json.dump(report, open(os.path.join(args.out, "qc_report.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)

    lines = []
    if report["trust"] == "trusted":
        lines.append("8 条规则全部通过，标记可信；种子 v%s，%d 队。" % (report["seedVersion"], len(seed.get("items") or [])))
    elif report["trust"] == "failed" and "gate" in report:
        lines.append("数据未通过前置校验（%s），已拦截，未进入规则判定。" % ",".join(sorted({g["gate"] for g in report["gate"]})))
        for g in report["gate"]:
            lines.append("  · %s · %s · 实际 %s，应为 %s" % (g["gate"], g.get("team") or g.get("field"), g.get("actual"), g.get("expected")))
    else:
        for rid, r in sorted((k, v) for k, v in rules.data.items()):
            if r["pending"]:
                lines.append("规则 %s 待核（%s）：%s" % (rid, r["name"], r["note"]))
            elif not r["pass"]:
                for i in r["issues"][:8]:
                    lines.append("规则 %s 未过：%s · %s · %s，实际 %s，应为 %s（归因：%s）。" %
                                 (rid, i.get("team", "-"), i.get("player", "-"), i.get("field", "-"),
                                  i.get("actual", "-"), i.get("expected", "-"), i.get("cause", "-")))
                if len(r["issues"]) > 8:
                    lines.append("  …… %s 另有 %d 条" % (rid, len(r["issues"]) - 8))
    if report["trust"] == "trusted":
        for rid, r in sorted(rules.data.items()):
            lines.append("  · %s %s：%s" % (rid, r["name"], r["note"] or "通过"))
    nm = obs.get("note_missing") or []
    if nm:
        total = sum(len(x["players"]) for x in nm)
        lines.append("观察：%d 队备注未列全共 %d 人（不在规则判定内，仅提示展示层）" % (len(nm), total))
        for x in nm[:6]:
            lines.append("  · %s 缺 %d 人：%s" % (x["team"], len(x["players"]), ",".join(x["players"][:3])))
    if CALIBER:
        seen=set()
        uniq=[c for c in CALIBER if not (c["team"] in seen or seen.add(c["team"]))]
        lines.append("种子口径缺口（只标注，不改数据）：%d 条" % len(uniq))
        for c in uniq[:6]:
            lines.append("  · %s：%s" % (c["team"], c["issue"]))
    lines.append("缺口（只标注，不补数、不绕验证）：%d 场" % len(GAPS))
    for g in GAPS[:8]:
        lines.append("  · %s：%s" % (g["match"], g["gap"]))
    if len(GAPS) > 8:
        lines.append("  …… 另有 %d 场缺口" % (len(GAPS) - 8))
    lines.append("小结：trust=%s，规则 %d 过 / %d 不过 / %d 待核，问题 %d 条。" %
                 (report["trust"], report["summary"]["passed"], report["summary"]["failed"],
                  report["summary"].get("pending", 0), report["summary"]["issueCount"]))
    summary_txt = "\n".join(lines)
    open(os.path.join(args.out, "qc_summary.md"), "w", encoding="utf-8").write(summary_txt + "\n")
    print(summary_txt)
    return 0 if report["trust"] == "trusted" else (2 if "gate" in report else 1)


if __name__ == "__main__":
    sys.exit(main())
