"""
EPL 이적생 raw 데이터 수집 스크립트 (API-Football v3 + Transfermarkt 공개 프로필)
- 기본값은 2018(18/19) 시즌이며 `--season 2019` 처럼 원하는 시즌을 지정해 epl_transfers_{season}_raw.csv 로 저장한다.
- 실행 전 환경변수 API_FOOTBALL_KEY 를 설정하거나, 실행 시 프롬프트에 입력한다.
"""

import argparse
import hashlib
import json
import os
import re
import time
import unicodedata
from collections import Counter
from getpass import getpass
from pathlib import Path

import pandas as pd
import requests

# ==============================================================================
# 설정
# ==============================================================================
parser = argparse.ArgumentParser(description="리그별 이적생 raw 데이터 수집 스크립트")
parser.add_argument("--season", type=int, default=2018, help="수집할 시즌 시작 연도 (예: 2018 = 18/19)")
parser.add_argument("--league", type=int, default=39, help="API-Football 리그 ID (기본값: 39 = EPL, 140 = La Liga, 78 = Bundesliga)")
args = parser.parse_args()

BASE_URL = "https://v3.football.api-sports.io"
LEAGUE_ID = args.league
SEASON = args.season
PREV_SEASON = SEASON - 1
FINISHED_STATUSES = {"FT", "AET", "PEN"}

# Transfermarkt 공개 선수 프로필·이적 이력 (dcaribou/transfermarkt-datasets 공식 R2 배포)
TM_PLAYERS_URL = "https://pub-e682421888d945d684bcae8890b0ec20.r2.dev/data/players.csv.gz"
TM_TRANSFERS_URL = "https://pub-e682421888d945d684bcae8890b0ec20.r2.dev/data/transfers.csv.gz"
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
SUB_TO_POS_GROUP = {
    "GK": "Goalkeeper",
    "CB": "Defender",
    "FB": "Defender",
    "DM": "Midfielder",
    "CM": "Midfielder",
    "AM": "Midfielder",
    "Winger": "Attacker",
    "ST": "Attacker",
}

PROJECT_DIR = Path(__file__).resolve().parent
WINDOWS_CSV = PROJECT_DIR / "transfer_windows.csv"
CACHE_DIR = PROJECT_DIR / "cache_api"
FIXTURE_CACHE_DIR = CACHE_DIR / "fixtures"
TM_PLAYERS_CACHE = CACHE_DIR / "tm_players_dcaribou.csv.gz"
TM_TRANSFERS_CACHE = CACHE_DIR / "tm_transfers_dcaribou.csv.gz"
OUTPUT_CSV = PROJECT_DIR / (
    f"epl_transfers_{SEASON}_raw.csv"
    if LEAGUE_ID == 39
    else f"league_{LEAGUE_ID}_transfers_{SEASON}_raw.csv"
)
CACHE_DIR.mkdir(exist_ok=True)
FIXTURE_CACHE_DIR.mkdir(exist_ok=True)

API_KEY = os.environ.get("API_FOOTBALL_KEY") or getpass("API-Football 키: ")

windows = pd.read_csv(
    WINDOWS_CSV,
    parse_dates=["summer_from", "summer_to", "winter_from", "winter_to"],
).set_index("season")
TRANSFER_FROM = windows.loc[SEASON, "summer_from"]
SUMMER_TO = windows.loc[SEASON, "summer_to"]
WINTER_FROM = windows.loc[SEASON, "winter_from"]
TRANSFER_TO = windows.loc[SEASON, "winter_to"]
if pd.isna([TRANSFER_FROM, SUMMER_TO, WINTER_FROM, TRANSFER_TO]).any():
    raise ValueError(f"transfer_windows.csv 의 {SEASON} 시즌 이적 기간이 비어 있습니다.")

session = requests.Session()
session.headers.update({"x-apisports-key": API_KEY})
api_call_count = 0
cache_hit_count = 0
standings_cache = {}
league_fixtures_cache = {}


# ==============================================================================
# 공통 조회·파싱 함수
# ==============================================================================
def api_get(path, params, all_pages=False):
    global api_call_count, cache_hit_count

    cache_key_raw = json.dumps(
        {"path": path, "params": params, "all_pages": all_pages},
        sort_keys=True,
    )
    cache_hash = hashlib.md5(cache_key_raw.encode("utf-8")).hexdigest()[:16]
    cache_file = CACHE_DIR / f"{path.replace('/', '_')}_{cache_hash}.json"

    if cache_file.exists():
        cache_hit_count += 1
        return json.loads(cache_file.read_text(encoding="utf-8"))

    results = []
    page = 1
    while True:
        req_params = {**params, "page": page} if all_pages else params
        for attempt in range(4):
            try:
                res = session.get(f"{BASE_URL}/{path}", params=req_params, timeout=30)
                res.raise_for_status()
                break
            except requests.exceptions.RequestException:
                if attempt == 3:
                    raise
                time.sleep(1.5 * (attempt + 1))
        api_call_count += 1
        body = res.json()

        if body.get("errors"):
            raise RuntimeError(f"/{path} {req_params} 오류: {body['errors']}")

        results.extend(body["response"])
        total_pages = body.get("paging", {}).get("total", 1)
        time.sleep(0.35)

        if not all_pages or page >= total_pages:
            cache_file.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
            return results
        page += 1


def parse_number(value):
    if value is None:
        return None
    match = re.search(r"\d+", str(value))
    return int(match.group()) if match else None


def parse_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def get_standings_map(league_id, season_year):
    cache_key = (int(league_id), int(season_year))
    if cache_key in standings_cache:
        return standings_cache[cache_key]

    res = api_get("standings", {"league": cache_key[0], "season": cache_key[1]})
    team_map = {}

    if res and res[0].get("league", {}).get("standings"):
        for group in res[0]["league"]["standings"]:
            for entry in group:
                team_id = entry["team"]["id"]
                played = (entry.get("all") or {}).get("played")
                rank = entry.get("rank")

                # 복수 그룹(스테이지)이 있는 리그는 경기 수가 가장 큰 정규 테이블을 유지한다
                if team_id not in team_map or (played or 0) > (team_map[team_id][1] or 0):
                    team_map[team_id] = (rank, played)

    standings_cache[cache_key] = team_map
    return team_map


def count_team_games_before(league_id, season_year, team_id, cutoff_date=None):
    cache_key = (int(league_id), int(season_year))
    if cache_key not in league_fixtures_cache:
        res = api_get("fixtures", {"league": cache_key[0], "season": cache_key[1]})
        team_fixtures = {}
        seen_fixture_ids = set()

        for fixture in res:
            fixture_id = fixture["fixture"]["id"]
            status_short = (fixture["fixture"].get("status") or {}).get("short")
            if fixture_id in seen_fixture_ids or status_short not in FINISHED_STATUSES:
                continue
            seen_fixture_ids.add(fixture_id)

            fixture_date = (
                pd.to_datetime(fixture["fixture"]["date"], utc=True)
                .tz_convert("Europe/London")
                .tz_localize(None)
                .normalize()
            )
            for side in ("home", "away"):
                side_team_id = fixture["teams"][side]["id"]
                team_fixtures.setdefault(side_team_id, []).append((fixture_id, fixture_date))

        league_fixtures_cache[cache_key] = team_fixtures

    fixtures = league_fixtures_cache[cache_key].get(int(team_id), [])
    if not fixtures:
        return None
    if cutoff_date is None:
        return len(fixtures)
    return sum(date < cutoff_date for _, date in fixtures)


"""
1단계: 해당 시즌 EPL 20개 팀과 380경기 전체에서
       선수별 실제 출전·평점·라인업을 집계한다
"""
teams_res = api_get("teams", {"league": LEAGUE_ID, "season": SEASON})
epl_teams = {row["team"]["id"]: row["team"]["name"] for row in teams_res}

fixtures_res = api_get("fixtures", {"league": LEAGUE_ID, "season": SEASON})
fixture_ids = list(dict.fromkeys(f["fixture"]["id"] for f in fixtures_res))
expected_games = len(epl_teams) * (len(epl_teams) - 1)
if len(fixture_ids) != expected_games:
    raise RuntimeError(f"리그({LEAGUE_ID}) 고유 경기 수 이상({expected_games}경기 아님): {len(fixture_ids)}건")

# 경기 ID를 20개씩 묶어 lineups와 players를 한 번에 조회한다 (380경기 = 19회 호출)
fixtures_detail = []
for start_idx in range(0, len(fixture_ids), 20):
    batch_ids = "-".join(str(fid) for fid in fixture_ids[start_idx : start_idx + 20])
    batch_res = api_get("fixtures", {"ids": batch_ids})
    fixtures_detail.extend(batch_res)
    for fixture in batch_res:
        fid = fixture["fixture"]["id"]
        fx_file = FIXTURE_CACHE_DIR / f"fixture_{fid}.json"
        if not fx_file.exists():
            fx_file.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")

# 홈·원정 양쪽 lineups·players가 빠진 경기가 없는지 확인한다
incomplete_lineups = sum(len(fixture.get("lineups", [])) != 2 for fixture in fixtures_detail)
incomplete_players = sum(len(fixture.get("players", [])) != 2 for fixture in fixtures_detail)
print(
    f"[1단계] {SEASON} EPL 팀 {len(epl_teams)}개 / 경기 {len(fixtures_detail)}건 "
    f"(양팀 lineups 불완전 {incomplete_lineups}건, players 불완전 {incomplete_players}건)"
)
if incomplete_lineups > 0 or incomplete_players > 0:
    raise RuntimeError(
        f"경기 데이터 불완전 감지: lineups {incomplete_lineups}건, players {incomplete_players}건"
    )

# 팀별 경기 날짜 목록과 경기별 선수 출전·평점·선발 기록을 정리한다
team_match_dates = {team_id: [] for team_id in epl_teams}
match_rows = []

for fixture in fixtures_detail:
    match_date = (
        pd.to_datetime(fixture["fixture"]["date"], utc=True)
        .tz_convert("Europe/London")
        .tz_localize(None)
        .normalize()
    )

    for side in ("home", "away"):
        side_team_id = fixture["teams"][side]["id"]
        if side_team_id in team_match_dates:
            team_match_dates[side_team_id].append(match_date)

    # 경기별 실제 출전 시간(minutes > 0)과 평점을 (player_id, team_id) 키로 매핑한다
    player_match_stats = {}
    for team_block in fixture.get("players", []):
        team_id = team_block["team"]["id"]
        for player_entry in team_block["players"]:
            player_id = player_entry["player"]["id"]
            games = player_entry["statistics"][0]["games"] if player_entry.get("statistics") else {}
            minutes = games.get("minutes")
            rating = parse_float(games.get("rating"))
            if player_id is not None and minutes is not None and minutes > 0:
                player_match_stats[(player_id, team_id)] = (int(minutes), rating)

    # 매치데이 스쿼드(선발·벤치) 기준으로 행을 쌓고, 선발 시 포메이션·grid 좌표도 기록한다
    for lineup in fixture.get("lineups", []):
        team_id = lineup["team"]["id"]
        team_name = lineup["team"]["name"]
        formation = lineup.get("formation")

        squad_groups = (
            (1, lineup.get("startXI", [])),
            (0, lineup.get("substitutes", [])),
        )
        for is_start, slots in squad_groups:
            for slot in slots:
                player_info = slot["player"]
                if player_info["id"] is None:
                    continue

                minutes, rating = player_match_stats.get((player_info["id"], team_id), (0, None))
                grid = player_info.get("grid") if is_start else None
                role_tag = f"{formation}|{player_info.get('pos')}|{grid}" if is_start and grid else None

                match_rows.append({
                    "player_id": player_info["id"],
                    "player_name": player_info["name"],
                    "in_team_id": team_id,
                    "in_team_name": team_name,
                    "match_date": match_date,
                    "started": is_start,
                    "played": int(minutes > 0),
                    "minutes": minutes,
                    "rating": rating,
                    "role_tag": role_tag,
                })

# 팀별 38경기 정합성을 확인하고 시즌 종료일을 잡는다
bad_team_counts = {
    epl_teams[team_id]: len(dates)
    for team_id, dates in team_match_dates.items()
    if len(dates) != 38
}
if bad_team_counts:
    raise RuntimeError(f"팀별 EPL 경기 수 이상(38경기 아님): {bad_team_counts}")
season_end_date = max(max(dates) for dates in team_match_dates.values())

# 선수·팀 단위로 EPL 첫 시즌 기록(출전·단순/가중 평균 평점·최빈 선발 grid)을 집계한다
match_df = pd.DataFrame(match_rows)
epl_agg_rows = []

for (player_id, team_id), player_matches in match_df.groupby(["player_id", "in_team_id"]):
    rated_matches = player_matches[player_matches["rating"].notna()]
    rated_minutes = rated_matches["minutes"].sum()

    rating_mean = rated_matches["rating"].mean() if len(rated_matches) > 0 else None
    rating_weighted = (
        (rated_matches["rating"] * rated_matches["minutes"]).sum() / rated_minutes
        if len(rated_matches) > 0 and rated_minutes > 0
        else None
    )

    role_tags = [tag for tag in player_matches["role_tag"].dropna().tolist() if tag]
    top_role_tag = Counter(role_tags).most_common(1)[0][0] if role_tags else None

    epl_agg_rows.append({
        "season": SEASON,
        "player_id": int(player_id),
        "player_name": player_matches["player_name"].iloc[0],
        "in_team_id": int(team_id),
        "in_team_name": player_matches["in_team_name"].iloc[0],
        "epl_first_match_date": player_matches["match_date"].min(),
        "epl_last_match_date": player_matches["match_date"].max(),
        "epl_squad_games": int(len(player_matches)),
        "epl_starts": int(player_matches["started"].sum()),
        "epl_appearances": int(player_matches["played"].sum()),
        "epl_minutes": int(player_matches["minutes"].sum()),
        "epl_rated_games": int(len(rated_matches)),
        "epl_rating_mean": round(rating_mean, 4) if rating_mean is not None else None,
        "epl_rating_weighted": round(rating_weighted, 4) if rating_weighted is not None else None,
        "epl_top_start_grid": top_role_tag,
    })

season_squad = pd.DataFrame(epl_agg_rows)
print(f"[1단계] EPL 매치데이 스쿼드 선수·팀 {len(season_squad)}행 집계 완료")


"""
2단계: 직전 시즌(PREV_SEASON)에 이미 같은 팀 소속이었던 잔류 선수를 제외한다.
       승격팀 잔류자는 제외하고, EPL 타 팀에서 옮겨온 이적생은 유지한다
"""
prev_team_players = set()
for team_id in epl_teams:
    for item in api_get("players", {"team": team_id, "season": PREV_SEASON}, all_pages=True):
        prev_team_players.add((item["player"]["id"], team_id))

is_retained = season_squad.set_index(["player_id", "in_team_id"]).index.isin(prev_team_players)
candidates = season_squad[~is_retained].reset_index(drop=True)
print(f"[2단계] 직전 시즌 같은 팀 잔류 {is_retained.sum()}행 제외 → 신규 유입 후보 {len(candidates)}행")


"""
3단계: /transfers 이력을 보조 정보로 붙여
       원소속팀 임대 복귀를 제외하고 이적일·유형·시즌 중 이탈일을 매칭한다
"""
transfer_rows = []
for team_id in epl_teams:
    for item in api_get("transfers", {"team": team_id}):
        for transfer in item["transfers"]:
            team_in = transfer["teams"]["in"] or {}
            team_out = transfer["teams"]["out"] or {}
            transfer_rows.append({
                "player_id": item["player"]["id"],
                "transfer_date": pd.to_datetime(transfer["date"], format="%Y-%m-%d", errors="coerce"),
                "transfer_type": transfer["type"],
                "in_team_id": team_in.get("id"),
                "out_team_id": team_out.get("id"),
                "out_team_name": team_out.get("name"),
            })

all_transfers = pd.DataFrame(transfer_rows).drop_duplicates()

# 직전 시즌 기간에 원소속팀에서 임대를 나갔다가 돌아온 선수를 제외한다 (6월 여름 이적시장과 겹침 방지)
loan_out_mask = (
    (all_transfers["transfer_type"] == "Loan")
    & all_transfers["out_team_id"].isin(epl_teams)
    & all_transfers["transfer_date"].between(f"{PREV_SEASON}-06-01", f"{SEASON}-05-31")
)
loan_return_pairs = set(
    zip(all_transfers.loc[loan_out_mask, "player_id"], all_transfers.loc[loan_out_mask, "out_team_id"])
)
is_loan_return = candidates.set_index(["player_id", "in_team_id"]).index.isin(loan_return_pairs)
candidates = candidates[~is_loan_return].reset_index(drop=True)

# 시즌 이적 기간 내 유입 기록을 후보에 붙인다 (누락 선수는 transfer_date=NaT 로 남기되 버리지 않음)
window_in = (
    all_transfers[
        all_transfers["in_team_id"].isin(epl_teams)
        & all_transfers["transfer_date"].between(TRANSFER_FROM, TRANSFER_TO)
    ]
    .sort_values("transfer_date")
    .drop_duplicates(["player_id", "in_team_id"], keep="first")
    [["player_id", "in_team_id", "transfer_date", "transfer_type", "out_team_id", "out_team_name"]]
)
candidates = candidates.merge(window_in, on=["player_id", "in_team_id"], how="left")

# 1중 추가 차단: Back from Loan 및 다년 연속 임대 복귀(과거 같은 팀 Loan 출국 후 완전이적 없이 N/A·NaN 복귀)를 제외한다
multi_loan_return_mask = []
for cand in candidates.itertuples():
    ttype = "" if pd.isna(cand.transfer_type) else str(cand.transfer_type).strip()
    if ttype.lower() == "back from loan":
        multi_loan_return_mask.append(True)
        continue
    if ttype not in ("", "N/A"):
        multi_loan_return_mask.append(False)
        continue

    join_anchor = cand.transfer_date if pd.notna(cand.transfer_date) else cand.epl_first_match_date
    hist = all_transfers[
        (all_transfers["player_id"] == cand.player_id)
        & all_transfers["transfer_date"].notna()
        & (all_transfers["transfer_date"] < join_anchor)
    ]
    loan_outs = hist[(hist["out_team_id"] == cand.in_team_id) & (hist["transfer_type"] == "Loan")]
    if len(loan_outs) == 0:
        multi_loan_return_mask.append(False)
        continue

    last_loan_dt = loan_outs["transfer_date"].max()
    sold_after = hist[
        (hist["transfer_date"] > last_loan_dt)
        & (hist["out_team_id"] == cand.in_team_id)
        & (hist["transfer_type"].fillna("").str.startswith("€") | (hist["transfer_type"] == "Free"))
    ]
    multi_loan_return_mask.append(len(sold_after) == 0)

multi_loan_return_count = int(sum(multi_loan_return_mask))
if multi_loan_return_count > 0:
    candidates = candidates[~pd.Series(multi_loan_return_mask, index=candidates.index)].reset_index(drop=True)

# 합류 후 시즌 종료 전에 해당 팀을 떠난(임대/이적 아웃) 첫 이탈 기록을 찾아 붙인다
out_lookup = all_transfers[
    all_transfers["out_team_id"].isin(epl_teams)
    & all_transfers["transfer_date"].notna()
    & (all_transfers["transfer_date"] <= season_end_date)
].sort_values("transfer_date")

leave_dates = []
leave_types = []
leave_to_ids = []

for candidate in candidates.itertuples():
    join_anchor = candidate.transfer_date if pd.notna(candidate.transfer_date) else candidate.epl_first_match_date
    departures = out_lookup[
        (out_lookup["player_id"] == candidate.player_id)
        & (out_lookup["out_team_id"] == candidate.in_team_id)
        & (out_lookup["transfer_date"] > join_anchor)
    ]

    if len(departures) > 0:
        first_departure = departures.iloc[0]
        leave_dates.append(first_departure["transfer_date"])
        leave_types.append(first_departure["transfer_type"])
        leave_to_ids.append(first_departure["in_team_id"])
    else:
        leave_dates.append(pd.NaT)
        leave_types.append(None)
        leave_to_ids.append(None)

candidates["leave_date"] = leave_dates
candidates["leave_type"] = leave_types
candidates["leave_to_team_id"] = pd.Series(leave_to_ids, dtype="Int64")
print(
    f"[3단계] 원소속팀 임대 복귀 {is_loan_return.sum()}행 제외 → 후보 {len(candidates)}행 "
    f"(시즌 중 이탈 기록 {candidates['leave_date'].notna().sum()}행)"
)


"""
4단계: 후보 선수의 직전 시즌 성인 정규리그 전체 스탯과 선수 프로필을 조회한다.
       겨울 이적생은 동일 시즌 전반기·춘추제 완료 기록을 먼저 보고,
       여름 이적생은 직전 풀시즌(PREV_SEASON)만 조회한다
"""
non_senior_re = re.compile(r"U\d{2}|Youth|Reserve|All-Star|Premier League 2", re.IGNORECASE)
leagues_res = api_get("leagues", {"type": "league"})

senior_league_ids = set()
league_end_dates = {}
league_has_player_stats = {}
for league_row in leagues_res:
    league_id = league_row["league"]["id"]
    if not non_senior_re.search(league_row["league"]["name"] or ""):
        senior_league_ids.add(league_id)

    for season_info in league_row.get("seasons", []):
        if season_info.get("year") is None:
            continue
        season_year = int(season_info["year"])
        if season_info.get("end"):
            league_end_dates[(league_id, season_year)] = pd.to_datetime(
                season_info["end"], errors="coerce"
            )
        cov_fixtures = (season_info.get("coverage") or {}).get("fixtures") or {}
        league_has_player_stats[(league_id, season_year)] = bool(
            cov_fixtures.get("statistics_players")
        )

prev_epl_ids = {
    row["team"]["id"] for row in api_get("teams", {"league": LEAGUE_ID, "season": PREV_SEASON})
}

# 직전 시즌 스탯 중 동일 리그 내 복수 팀 이동 시 합산할 카운트 컬럼 매핑 (CSV 컬럼명, API 섹션, 키)
PREV_COUNT_FIELDS = [
    ("prev_appearances", "games", "appearences"),
    ("prev_lineups", "games", "lineups"),
    ("prev_minutes", "games", "minutes"),
    ("prev_sub_in", "substitutes", "in"),
    ("prev_sub_out", "substitutes", "out"),
    ("prev_sub_bench", "substitutes", "bench"),
    ("prev_shots_total", "shots", "total"),
    ("prev_shots_on", "shots", "on"),
    ("prev_goals_total", "goals", "total"),
    ("prev_goals_conceded", "goals", "conceded"),
    ("prev_assists", "goals", "assists"),
    ("prev_goals_saves", "goals", "saves"),
    ("prev_passes_total", "passes", "total"),
    ("prev_passes_key", "passes", "key"),
    ("prev_tackles_total", "tackles", "total"),
    ("prev_tackles_blocks", "tackles", "blocks"),
    ("prev_tackles_interceptions", "tackles", "interceptions"),
    ("prev_duels_total", "duels", "total"),
    ("prev_duels_won", "duels", "won"),
    ("prev_dribbles_attempts", "dribbles", "attempts"),
    ("prev_dribbles_success", "dribbles", "success"),
    ("prev_dribbles_past", "dribbles", "past"),
    ("prev_fouls_drawn", "fouls", "drawn"),
    ("prev_fouls_committed", "fouls", "committed"),
    ("prev_cards_yellow", "cards", "yellow"),
    ("prev_cards_yellowred", "cards", "yellowred"),
    ("prev_cards_red", "cards", "red"),
    ("prev_penalty_won", "penalty", "won"),
    ("prev_penalty_committed", "penalty", "commited"),
    ("prev_penalty_scored", "penalty", "scored"),
    ("prev_penalty_missed", "penalty", "missed"),
    ("prev_penalty_saved", "penalty", "saved"),
]

player_stats_cache = {}
same_league_teams_by_row = {}
prev_records = []

for candidate in candidates.itertuples():
    ref_window_date = (
        candidate.transfer_date
        if pd.notna(candidate.transfer_date)
        else candidate.epl_first_match_date
    )
    is_winter_candidate = ref_window_date >= WINTER_FROM
    seasons_to_check = [SEASON, PREV_SEASON] if is_winter_candidate else [PREV_SEASON]

    valid_stats = []
    best_profile = None
    last_profile = None
    best_season_key = None

    for season_year in seasons_to_check:
        cache_key = (int(candidate.player_id), season_year)
        if cache_key not in player_stats_cache:
            player_stats_cache[cache_key] = api_get(
                "players", {"id": cache_key[0], "season": cache_key[1]}
            )

        res = player_stats_cache[cache_key]
        if not res:
            continue

        profile = res[0]["player"]
        last_profile = profile

        season_valid = []
        for stat in res[0]["statistics"]:
            stat_team_id = stat["team"]["id"]
            stat_league_id = stat["league"]["id"]
            appearances = stat["games"].get("appearences") or 0

            # 현재 영입 팀은 항상 제외하고, 동일 시즌(SEASON) 조회 시에만 중도 재이적/임대 나간 팀을 제외한다
            if stat_team_id == candidate.in_team_id:
                continue
            if (
                season_year == SEASON
                and pd.notna(candidate.leave_to_team_id)
                and stat_team_id == int(candidate.leave_to_team_id)
            ):
                continue

            if stat_league_id in senior_league_ids and appearances > 0:
                season_valid.append(stat)

        if season_valid:
            valid_stats = season_valid
            best_profile = profile
            best_season_key = season_year
            break

    # 직전 성인 기록이 없더라도 응답에 있는 선수 프로필(이름·생년월일·신체 조건)은 보존한다
    profile_src = best_profile or last_profile or {}
    record = {
        "player_id": candidate.player_id,
        "in_team_id": candidate.in_team_id,
        "player_firstname": profile_src.get("firstname"),
        "player_lastname": profile_src.get("lastname"),
        "birth_date": (profile_src.get("birth") or {}).get("date"),
        "nationality": profile_src.get("nationality"),
        "height_cm": parse_number(profile_src.get("height")),
        "weight_kg": parse_number(profile_src.get("weight")),
        "prev_season_key": best_season_key,
    }
    if not valid_stats:
        prev_records.append(record)
        continue

    # 주 리그(최다 출전시간 항목 기준)를 고르고, 같은 리그 안의 여러 팀 기록은 하나로 합산한다
    best_entry = max(valid_stats, key=lambda stat: stat["games"].get("minutes") or 0)
    best_league_id = best_entry["league"]["id"]
    same_league_stats = [stat for stat in valid_stats if stat["league"]["id"] == best_league_id]

    raw_position = best_entry["games"].get("position")
    norm_position = "Attacker" if raw_position == "Forward" else raw_position
    same_league_teams_by_row[(int(candidate.player_id), int(candidate.in_team_id))] = {
        stat["team"]["id"] for stat in same_league_stats
    }

    record.update({
        "prev_team_id": best_entry["team"]["id"],
        "prev_team_name": best_entry["team"]["name"],
        "prev_league_id": best_league_id,
        "prev_league_name": best_entry["league"]["name"],
        "prev_league_country": best_entry["league"].get("country"),
        "prev_league_has_player_stats": league_has_player_stats.get((best_league_id, best_season_key), False),
        "prev_position": norm_position,
        "prev_senior_team_count": len({stat["team"]["id"] for stat in valid_stats}),
        "prev_senior_league_count": len({stat["league"]["id"] for stat in valid_stats}),
        "prev_total_appearances": sum(stat["games"].get("appearences") or 0 for stat in valid_stats),
        "prev_total_lineups": sum(stat["games"].get("lineups") or 0 for stat in valid_stats),
        "prev_total_minutes": sum(stat["games"].get("minutes") or 0 for stat in valid_stats),
    })

    # 동일 리그 내 카운트 스탯 합산 (모든 팀에서 결측인 항목만 None 유지)
    for col_name, section_key, field_key in PREV_COUNT_FIELDS:
        values = [
            (stat.get(section_key) or {}).get(field_key)
            for stat in same_league_stats
            if (stat.get(section_key) or {}).get(field_key) is not None
        ]
        record[col_name] = sum(values) if values else None

    # 평점은 동일 리그 내 출전시간 가중 평균으로 합친다 (패스 정확도·돌파 허용은 6단계 개별 경기에서 산출)
    weighted_ratings = [
        (parse_float((stat.get("games") or {}).get("rating")), stat["games"].get("minutes") or 0)
        for stat in same_league_stats
    ]
    weighted_ratings = [(val, mins) for val, mins in weighted_ratings if val is not None]
    if not weighted_ratings:
        record["prev_rating"] = None
    elif sum(mins for _, mins in weighted_ratings) > 0:
        total_mins = sum(mins for _, mins in weighted_ratings)
        record["prev_rating"] = round(sum(val * mins for val, mins in weighted_ratings) / total_mins, 4)
    else:
        record["prev_rating"] = round(sum(val for val, _ in weighted_ratings) / len(weighted_ratings), 4)

    record["prev_passes_accuracy"] = None
    prev_records.append(record)

candidates = candidates.merge(pd.DataFrame(prev_records), on=["player_id", "in_team_id"], how="left")
print(f"[4단계] 직전 성인 리그 스탯 조회 완료 ({len(player_stats_cache)}건 조회)")


"""
5단계: 타 팀 이력이 있는 선수만 최종 이적생으로 확정하고,
       재적 기간 팀 경기 수와 이적 시점 나이를 계산한다
"""
has_external_origin = candidates["prev_team_id"].notna() | candidates["transfer_date"].notna()
youth_promoted_count = int((~has_external_origin).sum())
arrivals = candidates[has_external_origin].copy().reset_index(drop=True)

arrivals["out_team_id"] = arrivals["out_team_id"].fillna(arrivals["prev_team_id"]).astype("Int64")
arrivals["out_team_name"] = arrivals["out_team_name"].fillna(arrivals["prev_team_name"])

# 직전 시즌 실제 EPL 리그 소속 여부로 판별한다 (승격팀 챔피언십 출신 오판 방지)
arrivals["from_epl"] = (
    (arrivals["prev_league_id"] == LEAGUE_ID)
    | (arrivals["prev_league_id"].isna() & arrivals["out_team_id"].isin(prev_epl_ids))
)

# WINTER_FROM(1월 1일) 기준으로 여름/겨울 이적생을 구분한다 (이적일 누락 여름 이적생 오분류 방지)
arrivals["transfer_window"] = (
    arrivals["transfer_date"]
    .fillna(arrivals["epl_first_match_date"])
    .ge(WINTER_FROM)
    .map({False: "summer", True: "winter"})
)

# 이적 합류 시점~시즌 종료 사이 소속팀이 치르는 EPL 잔여 경기 수를 계산한다
# (시즌 중도 이탈 leave_date 는 이적 당일 알 수 없는 미래 정보이므로 분모 절단에 사용하지 않는다)
join_ref_dates = []
remaining_games = []

for arrival in arrivals.itertuples():
    team_dates = team_match_dates.get(int(arrival.in_team_id), [])
    default_join_date = min(team_dates) if arrival.transfer_window == "summer" else arrival.epl_first_match_date

    if pd.notna(arrival.transfer_date):
        join_ref = min(arrival.transfer_date, arrival.epl_first_match_date)
    else:
        join_ref = default_join_date

    join_ref_dates.append(join_ref)
    active_match_count = sum(date >= join_ref for date in team_dates)
    remaining_games.append(active_match_count)

arrivals["epl_join_ref_date"] = join_ref_dates
arrivals["epl_team_remaining_games"] = remaining_games

# 이적 시점 기준 만 나이 계산 (transfer_date 누락 시 합류 기준일 epl_join_ref_date 사용)
age_ref_dates = arrivals["transfer_date"].fillna(arrivals["epl_join_ref_date"])
birth_dt = pd.to_datetime(arrivals["birth_date"], errors="coerce")
arrivals["age_at_transfer"] = ((age_ref_dates - birth_dt).dt.days / 365.25).round(2)


"""
6단계: 영입 팀 직전 시즌 EPL 순위와 직전 소속 팀의 리그 경기 수·순위를 붙인다.
       진행 중이던 유럽 리그 전반기(겨울 이적)는 미래 순위 누수를 막기 위해 순위를 비우고,
       이적 기준일 직전까지 실제로 치른 경기 수만 /fixtures 로 계산한다
"""
# 영입 팀의 직전 시즌 EPL 순위 (승격팀은 None, dest_team_promoted=1)
prev_epl_standings = get_standings_map(LEAGUE_ID, PREV_SEASON)
arrivals["dest_team_prev_epl_rank"] = arrivals["in_team_id"].map(
    lambda team_id: prev_epl_standings.get(int(team_id), (None, None))[0]
)
arrivals["dest_team_promoted"] = arrivals["dest_team_prev_epl_rank"].isna().astype(int)

# 직전 소속 팀의 리그 경기 수(출전율 분모)와 순위
prev_team_ranks = []
prev_team_league_games = []

for arrival in arrivals.itertuples():
    has_prev_team = (
        pd.notna(arrival.prev_league_id)
        and pd.notna(arrival.prev_season_key)
        and pd.notna(arrival.prev_team_id)
    )
    if not has_prev_team:
        prev_team_ranks.append(None)
        prev_team_league_games.append(None)
        continue

    prev_league_id = int(arrival.prev_league_id)
    prev_season_year = int(arrival.prev_season_key)
    prev_team_id = int(arrival.prev_team_id)

    season_end_for_league = league_end_dates.get((prev_league_id, prev_season_year))
    is_finished_before_join = (
        (season_end_for_league < arrival.epl_join_ref_date)
        if pd.notna(season_end_for_league)
        else (prev_season_year < SEASON)
    )

    if is_finished_before_join:
        standings_map = get_standings_map(prev_league_id, prev_season_year)
        rank, standings_played = standings_map.get(prev_team_id, (None, None))
        # 비빅5 2017 /standings 가 시즌 중간에 멈춘 사례가 있어 완료 경기 수는 /fixtures 기준으로 센다
        fixtures_played = count_team_games_before(prev_league_id, prev_season_year, prev_team_id)
        prev_team_ranks.append(rank)
        prev_team_league_games.append(fixtures_played if fixtures_played is not None else standings_played)
    else:
        played_before_join = count_team_games_before(
            prev_league_id, prev_season_year, prev_team_id, arrival.epl_join_ref_date
        )
        prev_team_ranks.append(None)
        prev_team_league_games.append(played_before_join)

arrivals["prev_team_rank"] = prev_team_ranks
arrivals["prev_team_league_games"] = prev_team_league_games

# 상세 스탯 제공 리그(statistics_players=True)의 직전 소속 팀 경기만 /fixtures?ids= 로 보강한다.
# /players 에서 누락·혼재되던 dribbles.past(돌파 허용)와 passes.accuracy(진짜 %)를 경기별 집계로 채운다
row_allowed_fixtures = {}
all_needed_fids = set()

for arrival in arrivals.itertuples():
    if (
        not bool(arrival.prev_league_has_player_stats)
        or pd.isna(arrival.prev_league_id)
        or pd.isna(arrival.prev_season_key)
        or pd.isna(arrival.prev_team_id)
    ):
        continue

    prev_league_id = int(arrival.prev_league_id)
    prev_season_year = int(arrival.prev_season_key)
    season_end_for_league = league_end_dates.get((prev_league_id, prev_season_year))
    is_finished_before_join = (
        (season_end_for_league < arrival.epl_join_ref_date)
        if pd.notna(season_end_for_league)
        else (prev_season_year < SEASON)
    )

    league_team_map = league_fixtures_cache.get((prev_league_id, prev_season_year), {})
    row_key = (int(arrival.player_id), int(arrival.in_team_id))
    prev_team_ids = same_league_teams_by_row.get(row_key, {int(arrival.prev_team_id)})

    allowed_pairs = []
    for team_id in prev_team_ids:
        for fid, fdate in league_team_map.get(int(team_id), []):
            if is_finished_before_join or fdate < arrival.epl_join_ref_date:
                allowed_pairs.append((fid, int(team_id)))
                all_needed_fids.add(fid)

    row_allowed_fixtures[row_key] = allowed_pairs

# 경기 ID별 캐시(cache_api/fixtures/fixture_{fid}.json)에서 먼저 읽고 없는 경기만 20건 배치 호출한다
prev_fixture_details = {}
missing_fids = []
for fid in sorted(all_needed_fids):
    fx_file = FIXTURE_CACHE_DIR / f"fixture_{fid}.json"
    if fx_file.exists():
        cache_hit_count += 1
        prev_fixture_details[fid] = json.loads(fx_file.read_text(encoding="utf-8"))
    else:
        missing_fids.append(fid)

print(
    f"[6단계] 직전 시즌 상세 경기 {len(all_needed_fids)}건 대상 "
    f"(캐시 {len(prev_fixture_details)}건 / 신규 조회 {len(missing_fids)}건 = {(len(missing_fids) + 19) // 20}배치)"
)

for start_idx in range(0, len(missing_fids), 20):
    batch_ids = "-".join(str(fid) for fid in missing_fids[start_idx : start_idx + 20])
    batch_res = api_get("fixtures", {"ids": batch_ids})
    for fixture in batch_res:
        fid = fixture["fixture"]["id"]
        prev_fixture_details[fid] = fixture
        fx_file = FIXTURE_CACHE_DIR / f"fixture_{fid}.json"
        fx_file.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")

# 경기별 오프사이드 기록 여부 판별 (구형 비-EPL 리그처럼 API가 오프사이드를 기록하지 않는 경기/리그는 0이 아닌 결측(MAR)으로 유지한다)
league_season_off_counts = {}
fixture_has_off = {}
for fid, fixture in prev_fixture_details.items():
    lg = fixture.get("league") or {}
    ls_key = (lg.get("id"), lg.get("season"))
    has_off = any(
        (p.get("statistics") or [{}])[0].get("offsides") is not None
        for tb in fixture.get("players", [])
        for p in tb.get("players", [])
    )
    fixture_has_off[fid] = has_off
    tot_c, off_c = league_season_off_counts.get(ls_key, (0, 0))
    league_season_off_counts[ls_key] = (tot_c + 1, off_c + (1 if has_off else 0))

tracked_off_league_seasons = {
    ls_key
    for ls_key, (tot_c, off_c) in league_season_off_counts.items()
    if tot_c > 0 and (off_c / tot_c) >= 0.50
}

# 경기별 선수 통계를 (fixture_id, player_id, team_id) 키로 인덱싱한다
prev_fx_player_map = {}
for fid, fixture in prev_fixture_details.items():
    lg = fixture.get("league") or {}
    off_tracked = fixture_has_off.get(fid, False) or ((lg.get("id"), lg.get("season")) in tracked_off_league_seasons)
    for team_block in fixture.get("players", []):
        team_id = team_block["team"]["id"]
        for player_entry in team_block["players"]:
            player_id = player_entry["player"]["id"]
            if player_id is None or not player_entry.get("statistics"):
                continue

            st = player_entry["statistics"][0]
            minutes = (st.get("games") or {}).get("minutes")
            if minutes is None or minutes <= 0:
                continue

            dribbles_past = (st.get("dribbles") or {}).get("past") or 0
            offsides_val = (st.get("offsides") or 0) if off_tracked else None
            passes_block = st.get("passes") or {}
            passes_total = passes_block.get("total") or 0
            raw_acc = passes_block.get("accuracy")

            acc_pct = None
            if raw_acc is not None:
                raw_str = str(raw_acc).strip()
                if raw_str.endswith("%"):
                    acc_pct = parse_float(raw_str[:-1])
                else:
                    num_acc = parse_float(raw_str)
                    if num_acc is not None and passes_total > 0 and num_acc <= passes_total:
                        acc_pct = (num_acc / passes_total) * 100.0

            prev_fx_player_map[(fid, int(player_id), int(team_id))] = (
                int(dribbles_past),
                int(passes_total),
                acc_pct,
                int(offsides_val) if offsides_val is not None else None,
                int(minutes) if offsides_val is not None else 0,
            )

# 선수별로 허용된 직전 시즌 경기만 집계해 prev_dribbles_past, prev_passes_accuracy, prev_offsides 를 채운다
fx_matches_list = []
fx_dribbles_past_list = []
fx_passes_acc_list = []
fx_offsides_list = []
fx_offsides_mins_list = []

for arrival in arrivals.itertuples():
    row_key = (int(arrival.player_id), int(arrival.in_team_id))
    allowed_pairs = row_allowed_fixtures.get(row_key)
    if not allowed_pairs:
        fx_matches_list.append(None)
        fx_dribbles_past_list.append(None)
        fx_passes_acc_list.append(None)
        fx_offsides_list.append(None)
        fx_offsides_mins_list.append(None)
        continue

    matched_records = [
        prev_fx_player_map[(fid, int(arrival.player_id), team_id)]
        for fid, team_id in allowed_pairs
        if (fid, int(arrival.player_id), team_id) in prev_fx_player_map
    ]
    if not matched_records:
        fx_matches_list.append(0)
        fx_dribbles_past_list.append(None)
        fx_passes_acc_list.append(None)
        fx_offsides_list.append(None)
        fx_offsides_mins_list.append(None)
        continue

    fx_matches_list.append(len(matched_records))
    fx_dribbles_past_list.append(sum(rec[0] for rec in matched_records))

    acc_weighted_sum = sum(rec[2] * rec[1] for rec in matched_records if rec[2] is not None and rec[1] > 0)
    acc_pass_weight = sum(rec[1] for rec in matched_records if rec[2] is not None and rec[1] > 0)
    fx_passes_acc_list.append(round(acc_weighted_sum / acc_pass_weight, 2) if acc_pass_weight > 0 else None)

    off_mins = sum(rec[4] for rec in matched_records if rec[3] is not None)
    if off_mins > 0:
        fx_offsides_list.append(sum(rec[3] for rec in matched_records if rec[3] is not None))
        fx_offsides_mins_list.append(off_mins)
    else:
        fx_offsides_list.append(None)
        fx_offsides_mins_list.append(None)

arrivals["prev_fx_matches"] = fx_matches_list
arrivals["prev_dribbles_past"] = fx_dribbles_past_list
arrivals["prev_passes_accuracy"] = fx_passes_acc_list
arrivals["prev_offsides"] = fx_offsides_list
arrivals["prev_offsides_minutes"] = fx_offsides_mins_list


"""
7단계: Transfermarkt 공개 프로필(dcaribou/transfermarkt-datasets)과
       생년월일 + 풀네임 토큰 매칭(Entity Resolution)으로 세부 포지션과 주발을 결합한다
"""
if not TM_PLAYERS_CACHE.exists():
    tm_res = requests.get(TM_PLAYERS_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    tm_res.raise_for_status()
    TM_PLAYERS_CACHE.write_bytes(tm_res.content)

tm_players = pd.read_csv(TM_PLAYERS_CACHE, low_memory=False)
tm_players["dob_clean"] = pd.to_datetime(tm_players["date_of_birth"], errors="coerce").dt.strftime("%Y-%m-%d")

# 악센트와 특수문자를 제거한 뒤 2글자 이상 토큰 집합으로 변환해 생년월일별로 인덱싱한다
tm_name_joined = (
    tm_players["name"].fillna("") + " "
    + tm_players["first_name"].fillna("") + " "
    + tm_players["last_name"].fillna("") + " "
    + tm_players["player_code"].fillna("")
)
tm_tokens_list = []
for raw_text in tm_name_joined:
    decomposed = unicodedata.normalize("NFKD", str(raw_text))
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9\s]", " ", ascii_only.lower())
    tm_tokens_list.append({tok for tok in cleaned.split() if len(tok) >= 2})
tm_players["name_tokens"] = tm_tokens_list

tm_by_dob = {
    dob: group
    for dob, group in tm_players.dropna(subset=["dob_clean"]).groupby("dob_clean")
}

tm_id_list = []
tm_pos_raw_list = []
sub_pos_list = []
pos_group_list = []
tm_foot_list = []

for arrival in arrivals.itertuples():
    dob_str = str(arrival.birth_date).strip()[:10] if pd.notna(arrival.birth_date) else None
    raw_api_name = " ".join(
        str(val) for val in (arrival.player_firstname, arrival.player_lastname, arrival.player_name)
        if pd.notna(val)
    )
    decomposed = unicodedata.normalize("NFKD", raw_api_name)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    api_tokens = {tok for tok in re.sub(r"[^a-z0-9\s]", " ", ascii_only.lower()).split() if len(tok) >= 2}

    matched_tm = None
    if dob_str and dob_str in tm_by_dob and api_tokens:
        scored = [
            (len(api_tokens & cand.name_tokens), cand)
            for cand in tm_by_dob[dob_str].itertuples()
        ]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        # 1위 후보가 1개 이상 일치하고 2위와 동점이 아닐 때만 확정 (쌍둥이·동명이인 오매칭 차단)
        if scored and scored[0][0] >= 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            matched_tm = scored[0][1]

    if matched_tm is not None:
        raw_sub = matched_tm.sub_position if pd.notna(matched_tm.sub_position) else None
        mapped_sub = TM_SUB_POSITION_MAP.get(raw_sub)
        mapped_group = SUB_TO_POS_GROUP.get(mapped_sub) or (
            arrival.prev_position if pd.notna(arrival.prev_position) else None
        )
        tm_id_list.append(int(matched_tm.player_id))
        tm_pos_raw_list.append(raw_sub)
        sub_pos_list.append(mapped_sub)
        pos_group_list.append(mapped_group)
        tm_foot_list.append(matched_tm.foot if pd.notna(matched_tm.foot) else None)
    else:
        tm_id_list.append(None)
        tm_pos_raw_list.append(None)
        sub_pos_list.append(None)
        pos_group_list.append(arrival.prev_position if pd.notna(arrival.prev_position) else None)
        tm_foot_list.append(None)

arrivals["tm_player_id"] = pd.Series(tm_id_list, dtype="Int64")
arrivals["tm_position_raw"] = tm_pos_raw_list
arrivals["sub_position"] = sub_pos_list
arrivals["pos_group"] = pos_group_list
arrivals["tm_foot"] = tm_foot_list
print(f"[7단계] Transfermarkt 세부 포지션 매칭 완료 ({arrivals['sub_position'].notna().sum()}/{len(arrivals)}행)")

# 2중 차단: Transfermarkt 이적 이력에서 U23/U21 포함 1:1 왕복 임대 복귀(A → B → A, 26개월 내 중간 타팀 이적 0건, FA/이적료 영입 제외)를 걸러낸다
if not TM_TRANSFERS_CACHE.exists():
    tm_tr_res = requests.get(TM_TRANSFERS_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    tm_tr_res.raise_for_status()
    TM_TRANSFERS_CACHE.write_bytes(tm_tr_res.content)

tm_tr_df = pd.read_csv(TM_TRANSFERS_CACHE, low_memory=False)
tm_tr_df["dt"] = pd.to_datetime(tm_tr_df["transfer_date"], errors="coerce")
needed_tm_ids = set(arrivals["tm_player_id"].dropna().astype(int).tolist())
tm_tr_sub = tm_tr_df[tm_tr_df["player_id"].isin(needed_tm_ids)]
tm_tr_by_pid = {int(pid): grp.sort_values("dt") for pid, grp in tm_tr_sub.groupby("player_id")}

CLUB_STOP_WORDS = {"city", "utd", "town", "albion", "hotspur", "wanderers", "palace", "forest", "villa"}
tm_round_trip_mask = []
prev_same_club_youth_mask = []
for arrival in arrivals.itertuples():
    ttype = "" if pd.isna(arrival.transfer_type) else str(arrival.transfer_type).strip()
    if ttype not in ("", "N/A"):
        tm_round_trip_mask.append(False)
        prev_same_club_youth_mask.append(False)
        continue

    team_clean = str(arrival.in_team_name).lower().replace("fc", "").replace("afc", "").replace("united", "utd").strip()
    team_toks = [t for t in team_clean.split() if len(t) >= 3 and t not in CLUB_STOP_WORDS] or team_clean.split()

    def is_same_club(club_name):
        if pd.isna(club_name):
            return False
        b = str(club_name).lower().replace("fc", "").replace("afc", "").replace("united", "utd").strip()
        return all(tok in b for tok in team_toks)

    # 2중 차단: Transfermarkt 이적 이력에서 U23/U21 포함 1:1 왕복 임대 복귀 자동 탐지
    is_rt = False
    if pd.notna(arrival.tm_player_id) and int(arrival.tm_player_id) in tm_tr_by_pid:
        hist = tm_tr_by_pid[int(arrival.tm_player_id)]
        jdate = arrival.transfer_date if pd.notna(arrival.transfer_date) else arrival.epl_first_match_date
        back_start = pd.Timestamp(f"{SEASON - 1}-09-01")
        back_rows = hist[
            hist["dt"].between(back_start, jdate + pd.Timedelta(days=45))
            & hist["to_club_name"].apply(is_same_club)
            & (~hist["from_club_name"].apply(is_same_club))
            & (hist["transfer_fee"].fillna(0) == 0)
        ]
        for br in back_rows.itertuples():
            out_rows = hist[
                (hist["dt"] < br.dt)
                & (hist["dt"] >= br.dt - pd.Timedelta(days=790))
                & hist["from_club_name"].apply(is_same_club)
                & (hist["to_club_id"] == br.from_club_id)
                & (hist["transfer_fee"].fillna(0) == 0)
            ]
            if len(out_rows) > 0:
                last_out = out_rows.iloc[-1]
                mid_moves = hist[(hist["dt"] > last_out["dt"]) & (hist["dt"] < br.dt)]
                after_ext = hist[
                    (hist["dt"] > br.dt)
                    & (hist["dt"] <= jdate)
                    & (~hist["to_club_name"].apply(is_same_club))
                ]
                if len(mid_moves) == 0 and len(after_ext) == 0:
                    is_rt = True
                    break
    tm_round_trip_mask.append(is_rt)

    # 3중 차단 (완전 자동 규칙): 직전 시즌(PREV_SEASON) /players 기록에 이미 동일 구단(U23/U21/U18/B팀 포함) 소속 이력이 있으면
    # 신규 외부 영입이 아닌 내부 유스 승격 또는 유스 임대 복귀로 판별해 자동 제외한다 (시즌·리그 무관 일반화)
    prev_pl = player_stats_cache.get((int(arrival.player_id), PREV_SEASON)) or []
    was_prev_club_member = any(
        is_same_club(stat.get("team", {}).get("name"))
        for item in prev_pl
        for stat in item.get("statistics", [])
    )
    prev_same_club_youth_mask.append((not is_rt) and was_prev_club_member)

tm_loan_return_count = int(sum(tm_round_trip_mask))
prev_youth_count = int(sum(prev_same_club_youth_mask))
if tm_loan_return_count > 0:
    removed_names = arrivals.loc[tm_round_trip_mask, "player_name"].tolist()
    print(f"[7단계] Transfermarkt U23/왕복 임대 복귀 자동 제외 ({tm_loan_return_count}행): {removed_names}")
if prev_youth_count > 0:
    removed_youth = arrivals.loc[prev_same_club_youth_mask, "player_name"].tolist()
    print(f"[7단계] 직전 시즌 동일 구단 산하(U23/U21/U18 등) 소속 이력 자동 제외 ({prev_youth_count}행): {removed_youth}")
if tm_loan_return_count > 0 or prev_youth_count > 0:
    drop_mask = pd.Series(tm_round_trip_mask, index=arrivals.index) | pd.Series(prev_same_club_youth_mask, index=arrivals.index)
    arrivals = arrivals[~drop_mask].reset_index(drop=True)


"""
8단계: 결과를 정렬해 raw CSV 로 저장하고 수집 요약 통계를 출력한다
"""
arrivals = arrivals.sort_values(["transfer_window", "in_team_name", "player_name"]).reset_index(drop=True)
if "season" not in arrivals.columns:
    arrivals.insert(0, "season", SEASON)
arrivals.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")

print(
    f"\n[완료] {SEASON}/{SEASON + 1} EPL 이적생 {len(arrivals)}행 저장 → {OUTPUT_CSV.name}\n"
    f"  - 자체 유스 승격 제외: {youth_promoted_count}행 | 시즌 중 이탈: {int(arrivals['leave_date'].notna().sum())}행\n"
    f"  - EPL → EPL: {int(arrivals['from_epl'].sum())}행 | "
    f"여름: {int((arrivals['transfer_window'] == 'summer').sum())}행 | "
    f"겨울: {int((arrivals['transfer_window'] == 'winter').sum())}행\n"
    f"  - /transfers 누락 복구: {int(arrivals['transfer_date'].isna().sum())}행 | "
    f"직전 스탯 결측: {int(arrivals['prev_minutes'].isna().sum())}행 | "
    f"세부 포지션 매칭: {int(arrivals['sub_position'].notna().sum())}/{len(arrivals)}행\n"
    f"  - API 실제 호출: {api_call_count}회 / 로컬 캐시 적중: {cache_hit_count}회"
)
