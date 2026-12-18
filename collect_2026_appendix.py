"""
Appendix 1 (26/27 EPL 여름 이적생) & Appendix 2 (2026-12-17 기준 유럽 5대리그 수비수 후보) 데이터 수집 스크립트.
- 기존 collect_data.py 및 2016~2025 파일은 일절 건드리지 않는다.
- API_FOOTBALL_KEY 환경변수를 사용하며, 모든 응답은 cache_api/ 에 캐싱한다.

실행 예시:
  $env:API_FOOTBALL_KEY = "YOUR_KEY"
  py collect_2026_appendix.py --part all
"""

import argparse
import hashlib
import json
import os
import re
import time
import unicodedata
from getpass import getpass
from pathlib import Path

import numpy as np
import pandas as pd
import requests

BASE_URL = "https://v3.football.api-sports.io"
AS_OF_DATE = pd.Timestamp("2026-12-17")
SEASON_26 = 2026
PREV_SEASON_25 = 2025
SUMMER_26_FROM = pd.Timestamp("2026-02-04")
SUMMER_26_TO = pd.Timestamp("2026-09-02")
FINISHED_STATUSES = {"FT", "AET", "PEN"}

TOP5_LEAGUES = {
    39: "EPL",
    140: "La Liga",
    135: "Serie A",
    78: "Bundesliga",
    61: "Ligue 1",
}
MAN_UTD_TEAM_ID = 33

TM_SUB_POSITION_MAP = {
    "Goalkeeper": "GK",
    "Centre-Back": "CB",
    "Sweeper": "CB",
    "Left-Back": "FB",
    "Right-Back": "FB",
    "Defensive Midfield": "DM",
    "Central Midfield": "CM",
    "Attacking Midfield": "AM",
    "Left Winger": "Winger",
    "Right Winger": "Winger",
    "Left Midfield": "Winger",
    "Right Midfield": "Winger",
    "Centre-Forward": "ST",
    "Second Striker": "ST",
}
DEFENDER_TM_SUBS = {"Left-Back", "Right-Back", "Centre-Back", "Sweeper"}

PROJECT_DIR = Path(__file__).resolve().parent
CACHE_DIR = PROJECT_DIR / "cache_api"
CACHE_DIR.mkdir(exist_ok=True)
TM_PLAYERS_CACHE = CACHE_DIR / "tm_players_dcaribou.csv.gz"
TM_TRANSFERS_CACHE = CACHE_DIR / "tm_transfers_dcaribou.csv.gz"
TM_VALUATIONS_CACHE = CACHE_DIR / "tm_valuations_dcaribou.csv.gz"

api_call_count = 0
cache_hit_count = 0


def norm_name(text):
    if pd.isna(text) or not text:
        return ""
    s = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-z0-9\s]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def parse_int(val):
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    m = re.search(r"\d+", str(val))
    return int(m.group()) if m else None


def parse_float(val):
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    try:
        return float(str(val).replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def make_api_getter(api_key):
    sess = requests.Session()
    sess.headers.update({"x-apisports-key": api_key})

    def api_get(path, params, all_pages=False, live_tag=None):
        global api_call_count, cache_hit_count
        key_payload = {"path": path, "params": params, "all_pages": all_pages}
        if live_tag:
            key_payload["live_tag"] = live_tag
        h = hashlib.md5(json.dumps(key_payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        prefix = f"{live_tag}_" if live_tag else ""
        cache_file = CACHE_DIR / f"{prefix}{path.replace('/', '_')}_{h}.json"
        if cache_file.exists():
            cache_hit_count += 1
            return json.loads(cache_file.read_text(encoding="utf-8"))

        results = []
        page = 1
        while True:
            req_params = {**params, "page": page} if all_pages else params
            body = None
            for attempt in range(5):
                try:
                    resp = sess.get(f"{BASE_URL}/{path}", params=req_params, timeout=30)
                except requests.exceptions.RequestException:
                    time.sleep(2 * (attempt + 1))
                    continue
                if resp.status_code == 429:
                    time.sleep(5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                body = resp.json()
                errs = body.get("errors")
                if errs and isinstance(errs, dict) and any("rateLimit" in str(k) or "rate" in str(v).lower() for k, v in errs.items()):
                    time.sleep(5 * (attempt + 1))
                    continue
                break
            if body is None:
                raise RuntimeError(f"API 요청 실패(재시도 초과): {path} {req_params}")
            api_call_count += 1
            results.extend(body.get("response", []))
            paging = body.get("paging") or {}
            if not all_pages or page >= int(paging.get("total", 1)):
                break
            page += 1
            time.sleep(0.12)

        cache_file.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
        return results

    return api_get


def load_tm_lookup():
    tm_p = pd.read_csv(TM_PLAYERS_CACHE, compression="gzip", low_memory=False)
    tm_p["dob_str"] = pd.to_datetime(tm_p["date_of_birth"], errors="coerce").dt.strftime("%Y-%m-%d")
    tm_p["name_norm"] = tm_p["name"].map(norm_name)
    tm_p["last_norm"] = tm_p["last_name"].fillna("").map(norm_name)

    # 최신 시장가치
    val_map = {}
    if TM_VALUATIONS_CACHE.exists():
        tm_v = pd.read_csv(TM_VALUATIONS_CACHE, compression="gzip", low_memory=False)
        tm_v["date"] = pd.to_datetime(tm_v["date"], errors="coerce")
        tm_v = tm_v.sort_values("date").dropna(subset=["market_value_in_eur"])
        val_map = tm_v.groupby("player_id")["market_value_in_eur"].last().to_dict()
    tm_p["latest_mv_eur"] = tm_p["player_id"].map(val_map).fillna(tm_p.get("market_value_in_eur"))

    by_dob = {}
    by_name = {}
    for row in tm_p.itertuples():
        rec = {
            "tm_player_id": row.player_id,
            "tm_name": row.name,
            "tm_sub_position": row.sub_position,
            "sub_position": TM_SUB_POSITION_MAP.get(row.sub_position),
            "foot": getattr(row, "foot", None),
            "height_in_cm": getattr(row, "height_in_cm", None),
            "market_value_eur": row.latest_mv_eur,
            "name_norm": row.name_norm,
            "last_norm": row.last_norm,
        }
        if pd.notna(row.dob_str):
            by_dob.setdefault(row.dob_str, []).append(rec)
        if row.name_norm:
            by_name.setdefault(row.name_norm, []).append(rec)

    tm_tr = pd.read_csv(TM_TRANSFERS_CACHE, compression="gzip", low_memory=False)
    tm_tr["transfer_date"] = pd.to_datetime(tm_tr["transfer_date"], errors="coerce")
    tm_tr_by_pid = {}
    for pid, grp in tm_tr.groupby("player_id"):
        tm_tr_by_pid[pid] = grp.sort_values("transfer_date", ascending=False)

    return by_dob, by_name, tm_tr_by_pid


def match_tm_player(name, full_name, dob_str, by_dob, by_name):
    n1 = norm_name(full_name or name)
    n2 = norm_name(name)
    tokens = set((n1 + " " + n2).split())

    cands = by_dob.get(dob_str, []) if dob_str else []
    if cands:
        best, best_score = None, -1
        for c in cands:
            ctok = set(c["name_norm"].split())
            score = len(tokens & ctok) * 2
            if c["last_norm"] and c["last_norm"] in tokens:
                score += 2
            if c["name_norm"] in (n1, n2):
                score += 5
            if score > best_score:
                best_score, best = score, c
        if best is not None and best_score >= 2:
            return best

    for key in (n1, n2):
        if key in by_name and len(by_name[key]) == 1:
            return by_name[key][0]
    return None


def get_standings_map(api_get, league_id, season_year, live_tag=None):
    res = api_get("standings", {"league": int(league_id), "season": int(season_year)}, live_tag=live_tag)
    team_map = {}
    if res and res[0].get("league", {}).get("standings"):
        for group in res[0]["league"]["standings"]:
            for entry in group:
                tid = entry["team"]["id"]
                played = (entry.get("all") or {}).get("played")
                rank = entry.get("rank")
                if tid not in team_map or (played or 0) > (team_map[tid][1] or 0):
                    team_map[tid] = (rank, played)
    return team_map


def parse_player_stat_block(st):
    games = st.get("games") or {}
    shots = st.get("shots") or {}
    goals = st.get("goals") or {}
    passes = st.get("passes") or {}
    tackles = st.get("tackles") or {}
    duels = st.get("duels") or {}
    dribbles = st.get("dribbles") or {}
    fouls = st.get("fouls") or {}
    cards = st.get("cards") or {}
    penalty = st.get("penalty") or {}
    return {
        "minutes": games.get("minutes") or 0,
        "appearances": games.get("appearences") or 0,
        "starts": games.get("lineups") or 0,
        "rating": parse_float(games.get("rating")),
        "position": games.get("position"),
        "goals": goals.get("total") or 0,
        "assists": goals.get("assists") or 0,
        "conceded": goals.get("conceded") or 0,
        "saves": goals.get("saves") or 0,
        "shots_total": shots.get("total") or 0,
        "shots_on": shots.get("on") or 0,
        "passes_total": passes.get("total") or 0,
        "passes_key": passes.get("key") or 0,
        "passes_accuracy": parse_float(passes.get("accuracy")),
        "tackles": tackles.get("total") or 0,
        "blocks": tackles.get("blocks") or 0,
        "interceptions": tackles.get("interceptions") or 0,
        "duels_total": duels.get("total") or 0,
        "duels_won": duels.get("won") or 0,
        "dribbles_attempts": dribbles.get("attempts") or 0,
        "dribbles_success": dribbles.get("success") or 0,
        "dribbles_past": dribbles.get("past") or 0,
        "fouls_drawn": fouls.get("drawn") or 0,
        "fouls_committed": fouls.get("committed") or 0,
        "yellow": cards.get("yellow") or 0,
        "red": cards.get("red") or 0,
        "pen_committed": penalty.get("commited") or 0,
    }


# ==============================================================================
# PART 1: Appendix 1 — 26/27 EPL 여름 이적생 (2026-12-17 기준)
# ==============================================================================
def collect_appendix1(api_get, by_dob, by_name):
    print("\n================ [Appendix 1] 26/27 EPL 여름 이적생 수집 시작 ================")
    live_tag = "asof_20261217"
    teams_res = api_get("teams", {"league": 39, "season": SEASON_26}, live_tag=live_tag)
    epl_teams_26 = {r["team"]["id"]: r["team"]["name"] for r in teams_res}

    # 25/26 EPL 최종 순위 및 팀 목록 (캐시 재사용)
    prev_epl_standings = get_standings_map(api_get, 39, PREV_SEASON_25)
    prev_epl_ids = set(prev_epl_standings.keys())

    # 26/27 완료된 경기(<= 2026-12-17)만 조회
    fixtures_res = api_get("fixtures", {"league": 39, "season": SEASON_26}, live_tag=live_tag)
    finished_fids = []
    for fx in fixtures_res:
        st_short = (fx["fixture"].get("status") or {}).get("short")
        fdate = pd.to_datetime(fx["fixture"]["date"], utc=True).tz_convert("Europe/London").tz_localize(None).normalize()
        if st_short in FINISHED_STATUSES and fdate <= AS_OF_DATE:
            finished_fids.append(fx["fixture"]["id"])
    finished_fids = list(dict.fromkeys(finished_fids))
    print(f"[App1-1] 26/27 EPL 완료 경기(~{AS_OF_DATE.date()}): {len(finished_fids)}건")

    fixtures_detail = []
    for i in range(0, len(finished_fids), 20):
        batch = "-".join(str(x) for x in finished_fids[i : i + 20])
        fixtures_detail.extend(api_get("fixtures", {"ids": batch}, live_tag=live_tag))

    # 경기별 매치데이 스쿼드 & 출전/평점 집계
    team_match_dates = {tid: [] for tid in epl_teams_26}
    squad_records = {}  # (player_id, team_id) -> dict
    for fx in fixtures_detail:
        fdate = pd.to_datetime(fx["fixture"]["date"], utc=True).tz_convert("Europe/London").tz_localize(None).normalize()
        for side in ("home", "away"):
            tid = fx["teams"][side]["id"]
            if tid in team_match_dates:
                team_match_dates[tid].append(fdate)

        # 라인업(선발+벤치)
        for lu in fx.get("lineups", []):
            tid = lu["team"]["id"]
            if tid not in epl_teams_26:
                continue
            for role, key in (("start", "startXI"), ("sub", "substitutes")):
                for entry in lu.get(key, []):
                    p = entry.get("player") or {}
                    pid = p.get("id")
                    if not pid:
                        continue
                    rec = squad_records.setdefault((int(pid), int(tid)), {
                        "player_id": int(pid),
                        "player_name": p.get("name"),
                        "in_team_id": int(tid),
                        "in_team_name": epl_teams_26[tid],
                        "epl_minutes": 0,
                        "epl_starts": 0,
                        "epl_appearances": 0,
                        "ratings": [],
                        "first_match_date": fdate,
                    })
                    if fdate < rec["first_match_date"]:
                        rec["first_match_date"] = fdate
                    if role == "start":
                        rec["epl_starts"] += 1

        # 선수별 출전/평점
        for tb in fx.get("players", []):
            tid = tb["team"]["id"]
            if tid not in epl_teams_26:
                continue
            for pentry in tb.get("players", []):
                pid = (pentry.get("player") or {}).get("id")
                sts = pentry.get("statistics") or []
                if not pid or not sts:
                    continue
                g = sts[0].get("games") or {}
                mins = g.get("minutes") or 0
                rat = parse_float(g.get("rating"))
                rec = squad_records.get((int(pid), int(tid)))
                if rec is None:
                    continue
                if mins > 0:
                    rec["epl_minutes"] += int(mins)
                    rec["epl_appearances"] += 1
                    if rat is not None:
                        rec["ratings"].append(rat)

    # 25/26 각 구단 스쿼드(작년에도 같은 팀에서 뛴 기존 선수 제외용) 확인
    # API-Football /players?league=39&season=2025 는 캐시되거나 ~30콜로 전체 EPL 25/26 소속 파악
    prev_epl_team_players = set()
    epl25_players = api_get("players", {"league": 39, "season": PREV_SEASON_25}, all_pages=True)
    for item in epl25_players:
        pid = (item.get("player") or {}).get("id")
        for st in item.get("statistics", []):
            tid = (st.get("team") or {}).get("id")
            mins = (st.get("games") or {}).get("minutes") or 0
            if pid and tid and mins > 0:
                prev_epl_team_players.add((int(pid), int(tid)))

    # 26/27 EPL 매치데이 스쿼드 중 25/26 동일 팀 출전 이력이 없는 후보만 /transfers 조회
    cand_keys = [k for k in squad_records if k not in prev_epl_team_players]
    print(f"[App1-2] 26/27 매치데이 합류 {len(squad_records)}명 중 25/26 동일팀 미출전 후보: {len(cand_keys)}명")

    rows = []
    for pid, tid in cand_keys:
        rec = squad_records[(pid, tid)]
        # 이적 이력 조회
        tr_res = api_get("transfers", {"player": pid}, live_tag=live_tag)
        transfers = tr_res[0].get("transfers", []) if tr_res else []

        matched_tr = None
        is_loan_return = False
        # 2026 여름 창(SUMMER_26_FROM ~ SUMMER_26_TO)에 in_team_id로 들어온 이적 탐색
        in_26 = []
        for t in transfers:
            tdate = pd.to_datetime(t.get("date"), errors="coerce")
            t_in = (t.get("teams") or {}).get("in", {}).get("id")
            t_out = (t.get("teams") or {}).get("out", {}).get("id")
            if pd.notna(tdate) and SUMMER_26_FROM <= tdate <= SUMMER_26_TO and t_in == tid:
                in_26.append((tdate, t, t_out))
        if in_26:
            in_26.sort(key=lambda x: x[0], reverse=True)
            tdate, t_obj, t_out = in_26[0]
            # 직전 이적이 tid -> t_out 임대였다면 임대 복귀로 판별
            for prev_t in transfers:
                pdate = pd.to_datetime(prev_t.get("date"), errors="coerce")
                pin = (prev_t.get("teams") or {}).get("in", {}).get("id")
                pout = (prev_t.get("teams") or {}).get("out", {}).get("id")
                ptype = str(prev_t.get("type") or "").lower()
                if pd.notna(pdate) and pdate < tdate and pout == tid and pin == t_out and "loan" in ptype:
                    if (tdate - pdate).days <= 450:
                        is_loan_return = True
                        break
            if is_loan_return:
                continue
            matched_tr = (tdate, t_obj, t_out)

        # 직전 시즌(25/26) 스탯 조회
        p25_res = api_get("players", {"id": pid, "season": PREV_SEASON_25})
        if not p25_res:
            continue
        p_info = p25_res[0].get("player") or {}
        st_list = p25_res[0].get("statistics") or []

        # 25/26에 동일 팀(tid)에서 1분이라도 뛰었거나(비-EPL 승격팀 등), 타 팀 기록이 전혀 없고 이적도 없으면 제외
        same_team_25 = any(((s.get("team") or {}).get("id") == tid and ((s.get("games") or {}).get("minutes") or 0) > 0) for s in st_list)
        if same_team_25 and matched_tr is None:
            continue

        # 성인 정규 리그 스탯(동일 팀 제외, 컵대회 제외) 중 최다 출전 리그 선택
        ext_league_stats = []
        for s in st_list:
            lg = s.get("league") or {}
            tm = s.get("team") or {}
            mins = (s.get("games") or {}).get("minutes") or 0
            lg_name = str(lg.get("name") or "").lower()
            if mins <= 0 or tm.get("id") == tid:
                continue
            if any(w in lg_name for w in ("cup", "champions league", "europa", "conference", "shield", "trophy", "friendly", "u21", "u19", "youth", "premier league 2")):
                continue
            ext_league_stats.append((mins, s))

        if not ext_league_stats and matched_tr is None:
            continue  # 유스 승격 등

        # 가장 많이 뛴 리그의 팀 스탯 집계
        prev_block = None
        prev_league_id = prev_league_name = prev_team_id = prev_team_name = None
        if ext_league_stats:
            ext_league_stats.sort(key=lambda x: x[0], reverse=True)
            top_s = ext_league_stats[0][1]
            prev_league_id = (top_s.get("league") or {}).get("id")
            prev_league_name = (top_s.get("league") or {}).get("name")
            prev_team_id = (top_s.get("team") or {}).get("id")
            prev_team_name = (top_s.get("team") or {}).get("name")
            prev_block = parse_player_stat_block(top_s)

        if prev_block is None or prev_block["minutes"] < 300:
            continue

        # 직전 팀 25/26 순위
        prev_standings = get_standings_map(api_get, prev_league_id, PREV_SEASON_25) if prev_league_id else {}
        prev_team_rank, prev_team_games = prev_standings.get(int(prev_team_id), (None, None)) if prev_team_id else (None, None)

        dob_str = (p_info.get("birth") or {}).get("date")
        full_name = f"{p_info.get('firstname') or ''} {p_info.get('lastname') or ''}".strip()
        tm_match = match_tm_player(p_info.get("name") or rec["player_name"], full_name, dob_str, by_dob, by_name)

        tdate = matched_tr[0] if matched_tr else pd.NaT
        tr_type = matched_tr[1].get("type") if matched_tr else None
        is_loan = 1 if (tr_type and "loan" in str(tr_type).lower()) else 0
        age_ref = tdate if pd.notna(tdate) else rec["first_match_date"]
        dob_dt = pd.to_datetime(dob_str, errors="coerce")
        age_at_tr = round((age_ref - dob_dt).days / 365.25, 2) if pd.notna(dob_dt) and pd.notna(age_ref) else None

        played_so_far = len(team_match_dates.get(tid, []))
        dest_prev_rank = prev_epl_standings.get(tid, (None, None))[0]

        rows.append({
            "season": SEASON_26,
            "player_id": pid,
            "player_name": p_info.get("name") or rec["player_name"],
            "full_name": full_name,
            "birth_date": dob_str,
            "age_at_transfer": age_at_tr,
            "height_cm": parse_int(p_info.get("height")) or (tm_match["height_in_cm"] if tm_match else None),
            "in_team_id": tid,
            "in_team_name": rec["in_team_name"],
            "dest_team_prev_epl_rank": dest_prev_rank,
            "dest_team_promoted": 1 if dest_prev_rank is None else 0,
            "transfer_date": tdate.strftime("%Y-%m-%d") if pd.notna(tdate) else None,
            "transfer_window": "summer",
            "transfer_type": tr_type,
            "is_loan": is_loan,
            "from_epl": prev_league_id == 39,
            "prev_league_id": prev_league_id,
            "prev_league_name": prev_league_name,
            "prev_team_id": prev_team_id,
            "prev_team_name": prev_team_name,
            "prev_team_rank": prev_team_rank,
            "prev_team_league_games": prev_team_games,
            "position": prev_block["position"],
            "tm_sub_position": tm_match["tm_sub_position"] if tm_match else None,
            "sub_position": tm_match["sub_position"] if tm_match else None,
            "market_value_eur": tm_match["market_value_eur"] if tm_match else None,
            "prev_minutes": prev_block["minutes"],
            "prev_appearances": prev_block["appearances"],
            "prev_starts": prev_block["starts"],
            "prev_rating": prev_block["rating"],
            "prev_goals": prev_block["goals"],
            "prev_assists": prev_block["assists"],
            "prev_conceded": prev_block["conceded"],
            "prev_saves": prev_block["saves"],
            "prev_shots_total": prev_block["shots_total"],
            "prev_shots_on": prev_block["shots_on"],
            "prev_passes_total": prev_block["passes_total"],
            "prev_passes_key": prev_block["passes_key"],
            "prev_passes_accuracy": prev_block["passes_accuracy"],
            "prev_tackles": prev_block["tackles"],
            "prev_blocks": prev_block["blocks"],
            "prev_interceptions": prev_block["interceptions"],
            "prev_duels_total": prev_block["duels_total"],
            "prev_duels_won": prev_block["duels_won"],
            "prev_dribbles_attempts": prev_block["dribbles_attempts"],
            "prev_dribbles_success": prev_block["dribbles_success"],
            "prev_dribbles_past": prev_block["dribbles_past"],
            "prev_fouls_drawn": prev_block["fouls_drawn"],
            "prev_fouls_committed": prev_block["fouls_committed"],
            "prev_yellow": prev_block["yellow"],
            "prev_red": prev_block["red"],
            "prev_pen_committed": prev_block["pen_committed"],
            "epl_minutes_asof_1217": rec["epl_minutes"],
            "epl_starts_asof_1217": rec["epl_starts"],
            "epl_appearances_asof_1217": rec["epl_appearances"],
            "epl_team_played_asof_1217": played_so_far,
            "epl_rating_mean_asof_1217": round(float(np.mean(rec["ratings"])), 4) if rec["ratings"] else None,
        })

    out_df = pd.DataFrame(rows).sort_values(["in_team_name", "player_name"]).reset_index(drop=True)
    out_path = PROJECT_DIR / "epl_transfers_2026_raw.csv"
    out_df.to_csv(out_path, index=False, encoding="utf-8-sig")
    print(f"[App1 완료] {len(out_df)}명 저장 -> {out_path}")
    return out_df


# ==============================================================================
# PART 2: Appendix 2 — 2026-12-17 기준 유럽 5대리그 수비수 (이번 시즌 이적생 제외, 임대 복귀 포함)
# ==============================================================================
def classify_summer_2026_status(pid, cur_team_id, tm_match, api_get, tm_tr_by_pid, live_tag):
    """
    2026-02-04 ~ 2026-12-17 사이에 cur_team_id 로 합류한 이적이 있는지 확인:
    - 신규 영구/임대 이적 -> 'new_transfer_excluded'
    - 임대 복귀(직전에 cur_team_id 에서 임대로 나갔다 돌아온 경우) -> 'loan_return'
    - 이번 시즌 이적 없음 -> 'stayed'
    """
    # 1) API-Football /transfers 조회
    tr_res = api_get("transfers", {"player": pid}, live_tag=live_tag)
    transfers = tr_res[0].get("transfers", []) if tr_res else []

    recent_in = []
    for t in transfers:
        tdate = pd.to_datetime(t.get("date"), errors="coerce")
        t_in = (t.get("teams") or {}).get("in", {}).get("id")
        t_out = (t.get("teams") or {}).get("out", {}).get("id")
        if pd.notna(tdate) and SUMMER_26_FROM <= tdate <= AS_OF_DATE and t_in == cur_team_id:
            recent_in.append((tdate, t, t_out))

    if recent_in:
        recent_in.sort(key=lambda x: x[0], reverse=True)
        tdate, t_obj, t_out = recent_in[0]
        ttype_raw = str(t_obj.get("type") or "").strip()
        ttype_low = ttype_raw.lower()
        # API-Football이 명시적으로 Return from loan 으로 표기한 경우 -> 임대 복귀
        if "return from loan" in ttype_low or "end of loan" in ttype_low:
            return "loan_return", tdate.strftime("%Y-%m-%d"), ttype_raw
        # 명시적으로 Transfer / Free agent / € / Loan(신규 임대) 인 경우 -> 이번 시즌 신규 이적 제외
        if any(k in ttype_low for k in ("transfer", "free", "loan", "€", "$", "m", "k")):
            return "new_transfer_excluded", tdate.strftime("%Y-%m-%d"), ttype_raw
        # type이 비어 있거나 N/A일 때만 직전(450일 이내) 역방향 임대로 임대 복귀 판별
        for pt in transfers:
            pdate = pd.to_datetime(pt.get("date"), errors="coerce")
            pin = (pt.get("teams") or {}).get("in", {}).get("id")
            pout = (pt.get("teams") or {}).get("out", {}).get("id")
            ptype = str(pt.get("type") or "").lower()
            if pd.notna(pdate) and pdate < tdate and pout == cur_team_id and pin == t_out and "loan" in ptype:
                if (tdate - pdate).days <= 450:
                    return "loan_return", tdate.strftime("%Y-%m-%d"), ttype_raw or "Return from loan"
        return "new_transfer_excluded", tdate.strftime("%Y-%m-%d"), ttype_raw

    # 2) Transfermarkt 이적 이력 보조 확인 (API-Football에 누락된 2026 여름 이적 보완)
    if tm_match and tm_match["tm_player_id"] in tm_tr_by_pid:
        grp = tm_tr_by_pid[tm_match["tm_player_id"]]
        rec_tm = grp[(grp["transfer_date"] >= SUMMER_26_FROM) & (grp["transfer_date"] <= AS_OF_DATE)]
        if not rec_tm.empty:
            top = rec_tm.iloc[0]
            # TM에서 transfer_fee가 NaN이고 1년 이내 역방향 이적이 있으면 임대 복귀로 간주
            to_id = top.get("to_club_id")
            from_id = top.get("from_club_id")
            tdate = top["transfer_date"]
            prior = grp[(grp["transfer_date"] < tdate) & (grp["from_club_id"] == to_id) & (grp["to_club_id"] == from_id)]
            if not prior.empty and (tdate - prior.iloc[0]["transfer_date"]).days <= 450:
                return "loan_return", tdate.strftime("%Y-%m-%d"), "TM_loan_return"
            return "new_transfer_excluded", tdate.strftime("%Y-%m-%d"), f"TM:{top.get('transfer_fee')}"

    return "stayed", None, None


def collect_appendix2(api_get, by_dob, by_name, tm_tr_by_pid):
    print("\n================ [Appendix 2] 2026-12-17 유럽 5대리그 수비수 수집 시작 ================")
    live_tag = "asof_20261217"

    raw_defenders = []
    for lid, lname in TOP5_LEAGUES.items():
        standings = get_standings_map(api_get, lid, SEASON_26, live_tag=live_tag)
        players_res = api_get("players", {"league": lid, "season": SEASON_26}, all_pages=True, live_tag=live_tag)
        cnt_lg = 0
        for item in players_res:
            p = item.get("player") or {}
            pid = p.get("id")
            if not pid:
                continue
            # 해당 리그 스탯만 필터
            lg_sts = [s for s in (item.get("statistics") or []) if (s.get("league") or {}).get("id") == lid]
            if not lg_sts:
                continue
            # 가장 많이 뛴 팀 스탯 선택
            lg_sts.sort(key=lambda s: (s.get("games") or {}).get("minutes") or 0, reverse=True)
            st = lg_sts[0]
            tid = (st.get("team") or {}).get("id")
            tname = (st.get("team") or {}).get("name")
            if tid == MAN_UTD_TEAM_ID:
                continue

            blk = parse_player_stat_block(st)
            if blk["minutes"] < 300:
                continue

            dob_str = (p.get("birth") or {}).get("date")
            full_name = f"{p.get('firstname') or ''} {p.get('lastname') or ''}".strip()
            tm_match = match_tm_player(p.get("name"), full_name, dob_str, by_dob, by_name)

            tm_sub = tm_match["tm_sub_position"] if tm_match else None
            is_def = (blk["position"] == "Defender") or (tm_sub in DEFENDER_TM_SUBS)
            if not is_def:
                continue

            sub_pos = tm_match["sub_position"] if (tm_match and tm_match["sub_position"] in ("FB", "CB")) else ("CB" if tm_sub in ("Centre-Back", "Sweeper") else "FB" if tm_sub in ("Left-Back", "Right-Back") else None)
            if sub_pos is None:
                continue  # 수비수 세부 포지션(FB/CB) 미확인 시 제외

            rank, played = standings.get(int(tid), (None, None))
            dob_dt = pd.to_datetime(dob_str, errors="coerce")
            age_jan27 = round((pd.Timestamp("2027-01-01") - dob_dt).days / 365.25, 2) if pd.notna(dob_dt) else None

            raw_defenders.append({
                "player_id": int(pid),
                "player_name": p.get("name"),
                "full_name": full_name,
                "birth_date": dob_str,
                "age_at_transfer": age_jan27,
                "nationality": p.get("nationality"),
                "height_cm": parse_int(p.get("height")) or (tm_match["height_in_cm"] if tm_match else None),
                "foot": tm_match["foot"] if tm_match else None,
                "tm_sub_position": tm_sub,
                "sub_position": sub_pos,
                "market_value_eur": tm_match["market_value_eur"] if tm_match else None,
                "prev_league_id": lid,
                "prev_league_name": lname,
                "from_epl": lid == 39,
                "prev_team_id": int(tid),
                "prev_team_name": tname,
                "prev_team_rank": rank,
                "prev_team_league_games": played,
                "prev_minutes": blk["minutes"],
                "prev_appearances": blk["appearances"],
                "prev_starts": blk["starts"],
                "prev_rating": blk["rating"],
                "prev_goals": blk["goals"],
                "prev_assists": blk["assists"],
                "prev_shots_total": blk["shots_total"],
                "prev_shots_on": blk["shots_on"],
                "prev_passes_total": blk["passes_total"],
                "prev_passes_key": blk["passes_key"],
                "prev_passes_accuracy": blk["passes_accuracy"],
                "prev_tackles": blk["tackles"],
                "prev_blocks": blk["blocks"],
                "prev_interceptions": blk["interceptions"],
                "prev_duels_total": blk["duels_total"],
                "prev_duels_won": blk["duels_won"],
                "prev_dribbles_attempts": blk["dribbles_attempts"],
                "prev_dribbles_success": blk["dribbles_success"],
                "prev_dribbles_past": blk["dribbles_past"],
                "prev_fouls_drawn": blk["fouls_drawn"],
                "prev_fouls_committed": blk["fouls_committed"],
                "prev_yellow": blk["yellow"],
                "prev_red": blk["red"],
                "prev_pen_committed": blk["pen_committed"],
                "_tm_match": tm_match,
            })
            cnt_lg += 1
        print(f"  - {lname:10s}: 300분+ 수비수(FB/CB) {cnt_lg}명")

    # 이번 시즌 신규 이적생 제외(임대 복귀 허용) 판별
    print(f"[App2-2] 총 {len(raw_defenders)}명 대상 2026 여름 이적 여부 판별 중...")
    for row in raw_defenders:
        status, tdate, ttype = classify_summer_2026_status(
            row["player_id"], row["prev_team_id"], row["_tm_match"], api_get, tm_tr_by_pid, live_tag
        )
        row["summer_2026_status"] = status
        row["last_transfer_date"] = tdate
        row["last_transfer_type"] = ttype
        del row["_tm_match"]

    all_df = pd.DataFrame(raw_defenders)
    print("  -> 2026 여름 이적 상태 분포:", all_df["summer_2026_status"].value_counts().to_dict())

    eligible_df = all_df[all_df["summer_2026_status"] != "new_transfer_excluded"].copy()
    eligible_df = eligible_df.sort_values(["prev_league_name", "prev_team_name", "player_name"]).reset_index(drop=True)

    out_all = PROJECT_DIR / "appendix2_top5_defenders_all_2026_1217.csv"
    out_elig = PROJECT_DIR / "appendix2_top5_defenders_eligible_2026_1217.csv"
    all_df.to_csv(out_all, index=False, encoding="utf-8-sig")
    eligible_df.to_csv(out_elig, index=False, encoding="utf-8-sig")
    print(f"[App2 완료] 전체 {len(all_df)}명 / 신규이적 제외 최종 후보 {len(eligible_df)}명 저장 -> {out_elig}")
    return eligible_df


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--part", choices=["app1", "app2", "all"], default="all")
    args = parser.parse_args()

    api_key = os.environ.get("API_FOOTBALL_KEY") or getpass("API-Football 키: ")
    api_get = make_api_getter(api_key)
    by_dob, by_name, tm_tr_by_pid = load_tm_lookup()

    if args.part in ("app1", "all"):
        collect_appendix1(api_get, by_dob, by_name)
    if args.part in ("app2", "all"):
        collect_appendix2(api_get, by_dob, by_name, tm_tr_by_pid)

    print(f"\n[종료] API 신규 호출: {api_call_count}건 | 캐시 재사용: {cache_hit_count}건")


if __name__ == "__main__":
    main()
