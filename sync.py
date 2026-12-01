#!/usr/bin/env python3
"""
Sync crawler output into Supabase, with crawl-run logging.

Runs in GitHub Actions (or locally). It crawls a round or a single match using
crawler.py, then UPSERTs the data into Supabase via the REST (PostgREST) API,
and records the outcome in the `crawl_runs` table so the website can show
live status + history.

Environment:
    SUPABASE_URL                 e.g. https://xxxx.supabase.co
    SUPABASE_SERVICE_ROLE_KEY    service_role secret (bypasses RLS)

Usage:
    python sync.py --jornada 31
    python sync.py --match https://www.zerozero.pt/jogo/.../11071716
    python sync.py --jornada 31 --run-id 42 --trigger manual --github-run-id 123
    python sync.py --competition la-liga --jornada 5
    python sync.py --competition la-liga --backfill        # all not-yet-final rounds
    python sync.py --competition la-liga --backfill --force # every round
    python sync.py --jornada 31 --dates-only               # dates/kickoffs only, no match visits
    python sync.py --dates-sweep                            # daily: current+next 2 rounds, every league

If --run-id is given (the site pre-created a 'queued' row), that row is updated;
otherwise a new crawl_runs row is created.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

import crawler
import jobstatus  # best-effort progress heartbeat for the runner tray

COMPETITION_SLUG = "liga-portuguesa"

# How far back the reporter sweep keeps retrying a finished match that still
# has no ratings. Bounds the retry window so a game the rating source never
# ends up covering doesn't get swept forever.
REPORTER_SWEEP_MAX_AGE_DAYS = 7

# zerozero keeps correcting a match's stats for hours after the whistle (missed
# yellows, sub minutes, assists), but nothing re-crawls a match once it's final.
# The hourly settle sweep re-crawls each finished match once, this long after
# kickoff (~12 h after the end), within a bounded window.
SETTLE_AFTER_HOURS = 14
SETTLE_MAX_AGE_DAYS = 7
SETTLE_MAX_PER_RUN = 30
# What the settle re-crawl records in zerozero_stat_history when it changes.
SETTLE_HISTORY_STATS = ("goals", "penalties_scored", "own_goals", "assists",
                        "yellow_cards", "red_card", "entered_min", "left_min")
# One pass at 14 h isn't always enough: zerozero added David Moreira's assist
# in Gil Vicente-Estoril (2026-11-29) only after that re-crawl. So every match
# gets one last zerozero re-crawl this long after kickoff (it can take ~48 h).
SETTLE_FINAL_AFTER_HOURS = 40

# Liga Lendária scores a round once, when the round's last match goes final
# (fixtures.isfinished flip -> auto-sim); a later correction only counts after
# a manual re-sim. So while a round's last match is being played, each earlier
# match of that round is re-checked once (zerozero re-crawl + A Bola re-fetch
# when a player is still unscored) so the fixes land before the round closes.
# The window runs from the last kickoff; the hourly settle sweep and the 30-min
# reporter sweep both fall inside it.
ROUND_END_WINDOW_HOURS = 3

# A Bola sometimes edits a crónica after we've read it (Académico-Alverca,
# 2026-11-28: Messeguem's rating appeared 6 min after our fetch). Once a match
# has ratings for both sides nothing re-read the page, so a match that still
# has a player who played without a score is re-fetched once, this long after
# kickoff, if its last fetch was before then.
REPORTER_RECHECK_AFTER_HOURS = 8


def _load_dotenv(path: str = ".env") -> None:
    """Load KEY=VALUE lines from a local .env (gitignored) for local runs.
    Does not override variables already set in the environment (so GitHub
    Actions secrets win, and .env simply doesn't exist there)."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(),
                                  val.strip().strip('"').strip("'"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ----------------------------------------------------------------------------
# Supabase REST helpers
# ----------------------------------------------------------------------------


class Supabase:
    def __init__(self, url: str | None = None, key: str | None = None):
        self.url = (url or os.environ.get("SUPABASE_URL", "")).rstrip("/")
        self.key = key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
        if not self.url or not self.key:
            raise RuntimeError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set.")
        self.session = requests.Session()
        self.session.headers.update({
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
        })

    # Transient transport/server failures worth retrying. A single TCP reset
    # (WinError 10054) or a momentary PostgREST 502/503/504 must NOT abort a long
    # run — a 48-team World Cup sync makes hundreds of REST calls in write_squads
    # alone, and losing the whole crawl to one dropped connection wastes the
    # (deliberately slow, throttled) zerozero scrape that produced the data.
    _RETRY_STATUS = frozenset({502, 503, 504})

    def _rest(self, method: str, path: str, *, prefer: str | None = None,
              retries: int = 4, **kw) -> requests.Response:
        headers = {"Prefer": prefer} if prefer else {}
        url = f"{self.url}/rest/v1/{path}"
        last_err: str | None = None
        for attempt in range(1, retries + 1):
            try:
                resp = self.session.request(
                    method, url, headers=headers, timeout=30, **kw)
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.ChunkedEncodingError) as err:
                # Transport-level failure (reset/timeout) — retry with backoff.
                last_err = str(err)
                if attempt == retries:
                    raise RuntimeError(
                        f"Supabase {method} {path} failed after {retries} "
                        f"attempts: {last_err}") from err
            else:
                if resp.ok:
                    return resp
                # HTTP errors: only the transient 5xx gateway codes are worth a
                # retry; a 4xx (bad payload, conflict) is deterministic, so fail
                # fast with the body to aid debugging.
                if resp.status_code not in self._RETRY_STATUS or attempt == retries:
                    raise RuntimeError(
                        f"Supabase {method} {path} -> "
                        f"{resp.status_code}: {resp.text}")
                last_err = f"{resp.status_code}: {resp.text[:200]}"
            backoff = min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5)
            print(f"  ! Supabase {method} {path} transient failure "
                  f"({attempt}/{retries}): {last_err}; retrying in "
                  f"{backoff:.1f}s", file=sys.stderr)
            time.sleep(backoff)
        # Unreachable (the loop either returns or raises), but keeps mypy happy.
        raise RuntimeError(f"Supabase {method} {path} failed: {last_err}")

    def upsert(self, table: str, rows: list[dict], on_conflict: str) -> None:
        if not rows:
            return
        self._rest("POST", f"{table}?on_conflict={on_conflict}",
                   prefer="resolution=merge-duplicates,return=minimal",
                   json=rows)

    def upsert_partial(self, table: str, rows: list[dict], on_conflict: str, *,
                       chunk: int = 50) -> tuple[int, list[tuple[dict, str]]]:
        """Like upsert(), but never lets one bad row sink the whole batch. Tries
        the bulk write first (fast path); on failure it splits into chunks and
        then single rows, so every good row still persists. Returns
        (saved_count, failures) where failures is [(row, error_message), ...]."""
        if not rows:
            return (0, [])
        try:
            self.upsert(table, rows, on_conflict)
            return (len(rows), [])
        except Exception:  # noqa: BLE001 - fall back to isolating the bad rows
            pass
        saved = 0
        failures: list[tuple[dict, str]] = []
        for i in range(0, len(rows), chunk):
            part = rows[i:i + chunk]
            try:
                self.upsert(table, part, on_conflict)
                saved += len(part)
            except Exception:  # noqa: BLE001 - narrow down to the offending rows
                for r in part:
                    try:
                        self.upsert(table, [r], on_conflict)
                        saved += 1
                    except Exception as err:  # noqa: BLE001
                        failures.append((r, str(err)))
        return (saved, failures)

    def insert_returning(self, table: str, row: dict) -> dict:
        resp = self._rest("POST", table, prefer="return=representation",
                           json=row)
        return resp.json()[0]

    def update(self, table: str, match: str, patch: dict) -> None:
        self._rest("PATCH", f"{table}?{match}", prefer="return=minimal",
                   json=patch)

    def delete(self, table: str, match: str) -> None:
        self._rest("DELETE", f"{table}?{match}", prefer="return=minimal")

    def insert(self, table: str, rows: list[dict]) -> None:
        if not rows:
            return
        self._rest("POST", table, prefer="return=minimal", json=rows)

    def rpc(self, fn: str, args: dict | None = None):
        """Call a Postgres function via PostgREST (/rpc/<fn>). Returns the parsed
        JSON body, or None for an empty (204) response."""
        resp = self._rest("POST", f"rpc/{fn}", json=args or {})
        if resp.status_code == 204 or not resp.text:
            return None
        return resp.json()

    # ---- job queue (see db/migration_job_queue.sql) -------------------------
    # These wrap the SECURITY DEFINER RPCs; workers call them with service_role.

    def claim_job(self, worker: str, *, lease_seconds: int = 120,
                  kinds: list[str] | None = None) -> dict | None:
        """Atomically claim the next pending job (FOR UPDATE SKIP LOCKED), or
        None if the queue is empty for the requested kinds. kinds=None = any."""
        result = self.rpc("claim_job", {
            "p_worker": worker, "p_lease_seconds": lease_seconds,
            "p_kinds": kinds})
        # PostgREST serializes a composite NULL return as a dict with all-null
        # fields rather than JSON null, so a plain `if not result` check misses
        # it. Normalize to None so the worker's idle branch fires correctly.
        if not result or result.get("id") is None:
            return None
        return result

    def heartbeat_job(self, job_id: int, worker: str, *,
                      lease_seconds: int = 120) -> bool:
        """Extend the lease; False means we lost it (job reclaimed) -> stop."""
        return bool(self.rpc("heartbeat_job", {
            "p_id": job_id, "p_worker": worker,
            "p_lease_seconds": lease_seconds}))

    def finish_job(self, job_id: int, status: str,
                   error: str | None = None) -> None:
        self.rpc("finish_job",
                 {"p_id": job_id, "p_status": status, "p_error": error})

    def enqueue_job(self, kind: str, params: dict | None = None, *,
                    dedupe_key: str | None = None, priority: int = 100) -> int:
        return self.rpc("enqueue_job", {
            "p_kind": kind, "p_params": params or {},
            "p_dedupe_key": dedupe_key, "p_priority": priority})

    def reclaim_jobs(self) -> int:
        return self.rpc("reclaim_jobs", {}) or 0

    def match_existing(self, ids: list[str]) -> dict[str, dict]:
        """Current status/schedule/competition_id of the given match ids, so a
        crawl can keep status moving forward only and never null out an
        already-known league (live/single-match crawls don't carry a
        competition), team id, round, or -- for the dates-only writer -- an
        already-known played_on/kickoff_at/url the round table didn't resolve
        this time."""
        if not ids:
            return {}
        inlist = ",".join(ids)
        resp = self._rest(
            "GET",
            f"matches?id=in.({inlist})"
            "&select=id,status,competition_id,home_team_id,away_team_id,round,"
            "played_on,kickoff_at,url")
        return {r["id"]: r for r in resp.json()}

    def competition_rounds_status(self, competition_id: str) -> dict[int, list[str]]:
        """Map each crawled round of a competition to its games' statuses, so a
        backfill can skip rounds that are already fully 'final' and (re)crawl
        rounds that are missing or still have scheduled/live games."""
        if not competition_id:
            return {}
        resp = self._rest(
            "GET", f"matches?competition_id=eq.{competition_id}&select=round,status")
        out: dict[int, list[str]] = {}
        for r in resp.json():
            rd = r.get("round")
            if rd is None:
                continue
            out.setdefault(rd, []).append(r.get("status"))
        return out

    def watch_list(self) -> list[dict]:
        """Matches flagged for live watching that aren't finished yet."""
        resp = self._rest(
            "GET", "matches?watch=is.true&status=neq.final"
            "&select=id,url,kickoff_at,status")
        return resp.json()

    def set_watch(self, match_id: str, on: bool) -> None:
        self.update("matches", f"id=eq.{match_id}", {"watch": on})

    def unscored_finished_matches(
        self, competition_id: str,
        max_age_days: int = REPORTER_SWEEP_MAX_AGE_DAYS,
    ) -> list[str]:
        """Match IDs in this competition that are final, played within the
        last `max_age_days` days, and still have at least one player with
        reporter_linked=false. Bounded to recent matches so a game the rating
        source never ends up covering doesn't get swept forever.

        A prior reporter-fetch attempt only takes a match out of the running
        when it found ratings for BOTH sides (a matches_reporter_link row with
        non-empty home_ratings AND away_ratings) -- at that point any
        remaining unlinked players are manual-linking gaps, not a missing
        fetch. An attempt that found nothing, or only one side, still leaves
        the match a candidate, so later sweeps keep retrying it until it
        succeeds or ages out. The one-side case matters for the big three
        (Benfica/Porto/Sporting): their two "as notas do X" pages are fetched
        independently, and one team's crónica routinely goes up well after
        the other's -- an `or` here would let the match drop out with the
        late side never filled in (e.g. Sporting's notas published 28 min
        after the sweep that already had Estrela da Amadora's)."""
        cutoff = (datetime.now(timezone.utc).date()
                  - timedelta(days=max_age_days)).isoformat()
        resp = self._rest(
            "GET",
            f"match_players?select=match_id,matches!inner(competition_id,status,played_on)"
            f"&matches.competition_id=eq.{competition_id}"
            f"&matches.status=eq.final"
            f"&matches.played_on=gte.{cutoff}"
            f"&reporter_linked=eq.false"
            f"&did_not_play=eq.false",
        )
        rows = resp.json()
        seen: set[str] = set()
        candidates: list[str] = []
        for r in rows:
            mid = r.get("match_id")
            if mid and mid not in seen:
                seen.add(mid)
                candidates.append(mid)
        if not candidates:
            return []
        inlist = ",".join(candidates)
        attempted = self._rest(
            "GET",
            f"matches_reporter_link?match_id=in.({inlist})"
            "&select=match_id,home_ratings,away_ratings",
        ).json()
        found = {r["match_id"] for r in attempted
                 if r.get("home_ratings") and r.get("away_ratings")}
        return [mid for mid in candidates if mid not in found]

    def active_competitions(self) -> list[dict]:
        """Competitions the scheduled sweep should consider (crawl_active=true).
        Falls back to every competition if the crawl_active column doesn't exist
        yet (pre-migration), so the sweep keeps working until the migration runs."""
        try:
            resp = self._rest(
                "GET", "competitions?crawl_active=is.true&select=id,slug,name")
            return resp.json()
        except Exception:  # noqa: BLE001 - missing column -> treat all as active
            resp = self._rest("GET", "competitions?select=id,slug,name")
            return resp.json()

    def round_status(self, competition_id: str, round_no: int) -> list[dict]:
        """Status + kickoff_at + id for every game in one round, so the sweep
        can decide whether to crawl and which games to skip."""
        resp = self._rest(
            "GET",
            f"matches?competition_id=eq.{competition_id}&round=eq.{round_no}"
            "&select=status,kickoff_at,id")
        return resp.json()

    def set_crawl_active(self, competition_id: str, active: bool) -> None:
        """Flip the scheduled-sweep flag. Best-effort: a pre-migration DB (no
        crawl_active column) simply logs and moves on."""
        try:
            self.update("competitions", f"id=eq.{competition_id}",
                        {"crawl_active": active})
        except Exception as err:  # noqa: BLE001 - non-fatal (e.g. pre-migration)
            print(f"  ! crawl_active={active} update failed for {competition_id}: "
                  f"{err}", file=sys.stderr)


# ----------------------------------------------------------------------------
# Row builders
# ----------------------------------------------------------------------------


def _competition_row(comp: dict) -> dict:
    return {
        "id": comp.get("id_edicao"),
        "name": comp.get("name"),
        # Derive the slug from the crawled competition; fall back to the Liga
        # default for legacy single-match/round runs that don't carry one.
        "slug": comp.get("slug") or COMPETITION_SLUG,
        "fase": comp.get("fase"),
        "updated_at": _now(),
    }


def _collect_entities(
        games: list[dict]) -> tuple[list[dict], list[dict], dict[str, str]]:
    """Dedupe all teams and players across the given games.

    Returns ``(teams, players, logos)``. Team rows stay uniform (id, name,
    updated_at) for the bulk upsert; per-team logos are returned separately and
    written by :func:`_persist_team_logos` — a heterogeneous upsert would null
    the badge of any team we saw without a logo this run (see roster_sync)."""
    teams: dict[str, dict] = {}
    players: dict[str, dict] = {}
    logos: dict[str, str] = {}
    now = _now()

    def add_team(t: dict) -> None:
        teams[t["id"]] = {"id": t["id"], "name": t["name"], "updated_at": now}
        if t.get("logo_url"):
            logos[t["id"]] = t["logo_url"]

    for g in games:
        for tkey in ("home_team", "away_team"):
            t = g.get(tkey)
            if t and t.get("id"):
                add_team(t)
        for p in g.get("players", []):
            if p.get("id"):
                players[p["id"]] = {"id": p["id"], "name": p["name"],
                                    "updated_at": now}
            pt = p.get("team")
            if pt and pt.get("id"):
                add_team(pt)
    return list(teams.values()), list(players.values()), logos


def _persist_team_logos(sb: "Supabase", logos: dict[str, str]) -> None:
    """PATCH teams.logo_url only for teams whose badge we captured this run, so a
    crawl that didn't see a team's logo never wipes an existing one. The teams
    were just upserted, so the rows exist; PATCH avoids an insert missing the
    NOT NULL teams.name. Mirrors roster_sync._persist_team_logos."""
    now = _now()
    for tid, logo in logos.items():
        try:
            sb.update("teams", f"id=eq.{tid}",
                      {"logo_url": logo, "updated_at": now})
        except Exception as err:  # noqa: BLE001 - non-fatal, keep syncing
            print(f"  ! logo update failed for team {tid}: {err}",
                  file=sys.stderr)


def _match_row(game: dict, *, competition_id: str | None, round_no: int | None,
               scraped_at: str | None, phase: str | None = None) -> dict:
    result = game.get("result") or {}
    has_score = result.get("home") is not None and result.get("away") is not None

    # A round (fixture) crawl only carries a score for matches that have been
    # played, so a scored fixture is final. Direct match-URL crawls default to
    # the crawler's status (currently 'scheduled' until live detection lands).
    status = game.get("status") or "scheduled"
    if round_no is not None and has_score:
        status = "final"

    row = {
        "id": game["game_id"],
        "competition_id": competition_id,
        "round": round_no,
        "played_on": game.get("date"),
        "url": game.get("url"),
        "home_team_id": (game.get("home_team") or {}).get("id"),
        "away_team_id": (game.get("away_team") or {}).get("id"),
        "home_score": result.get("home"),
        "away_score": result.get("away"),
        "status": status,
        "minute": game.get("minute"),
        "kickoff_at": game.get("kickoff_at"),
        "scraped_at": scraped_at or _now(),
        "updated_at": _now(),
    }
    # Only knockout fixtures carry a phase. Omitting the key for league/group
    # rounds means those crawls never touch the matches.phase column, so they
    # keep working even where the (additive) migration hasn't been applied.
    if phase is not None:
        row["phase"] = phase
    return row


def _match_event_rows(game: dict) -> list[dict]:
    now = _now()
    rows = []
    for p in game.get("players", []):
        team_id = (p.get("team") or {}).get("id")
        for ev in p.get("events", []):
            if ev.get("minute") is None:
                continue
            rows.append({
                "match_id": game["game_id"],
                "player_id": p["id"],
                "team_id": team_id,
                "event_type": ev["type"],
                "minute": ev["minute"],
                "extra_time": ev.get("extra"),
                "updated_at": now,
            })
    return rows


def _match_player_rows(game: dict) -> list[dict]:
    now = _now()
    rows = []
    # The crawler emits players in zerozero lineup order (home XI, away XI,
    # home subs, away subs); persist that order so the UI can mirror the site.
    for i, p in enumerate(game.get("players", [])):
        s = p["stats"]
        m = p.get("minutes", {})
        rows.append({
            "match_id": game["game_id"],
            "player_id": p["id"],
            "team_id": (p.get("team") or {}).get("id"),
            "order_index": i,
            "shirt_number": p.get("number"),
            "is_captain": p.get("captain", False),
            "is_starter": p.get("starter", False),
            "entered_min": m.get("entered"),
            "left_min": m.get("left"),
            "goals": s["goals"],
            "assists": s["assists"],
            "yellow_cards": s["yellow_cards"],
            "red_card": s["red_card"],
            "own_goals": s["own_goals"],
            "penalties_scored": s["penalties_scored"],
            "penalties_missed": s["penalties_missed"],
            "penalties_defended": s["penalties_defended"],
            "played_under_20m": s["played_under_20m"],
            "did_not_play": p.get("did_not_play", False),
            # zerozero's own values, kept even when an official (or manual)
            # value replaces the column -- see db/migration_official_apply.sql.
            "stat_crawled": {
                "goals": s["goals"], "penalties_scored": s["penalties_scored"],
                "assists": s["assists"], "yellow_cards": s["yellow_cards"],
                "red_card": s["red_card"], "own_goals": s["own_goals"],
                "entered_min": m.get("entered"), "left_min": m.get("left"),
                "played_under_20m": s["played_under_20m"],
            },
            "updated_at": now,
        })
    return rows


# ----------------------------------------------------------------------------
# Writing
# ----------------------------------------------------------------------------


def _prune_stale_match_players(sb: Supabase, new_rows: list[dict]) -> None:
    """Remove match_players rows this crawl's fresh lineup no longer confirms.

    upsert("match_players", ..., "match_id,player_id") only ever ADDS/updates
    rows keyed by (match_id, player_id); it can never remove one keyed on a
    DIFFERENT player_id. So when zerozero's own lineup box changes between
    crawls -- the concrete case: a wrong player linked in the lineup on the
    first crawl (e.g. because the right one, "Afonso Vieira", hadn't been
    scraped into the roster yet, so zerozero's OWN box briefly pointed at an
    unrelated existing profile, "Afonso Carvalho") gets corrected on a later
    crawl to name the right player under a DIFFERENT id -- the old row for the
    wrong player just lingers forever, still showing them as having played.
    Simply requiring the fresh count to be >= the stored count (an earlier
    version of this guard) doesn't catch this: dropping one spurious extra
    player is a net SHRINK, indistinguishable by count alone from a botched
    partial parse.

    So the safety check here isn't about size, it's about which segment of
    parse_lineups() a row came from. Its starters (the first two "Subtítulo"
    segments) are captured as a unit whenever the function returns anything at
    all -- there's no code path that parses one team's starting XI but not the
    other's, or half a lineup. So a fresh capture of a full 11-a-side XI for a
    team is trustworthy proof of what's on the pitch, and this reconciles
    every row the DB marks as having PLAYED (did_not_play=false, so a starter
    or a sub who came on) against that team's full fresh roster (starters +
    subs), deleting whichever ones the fresh crawl no longer lists at all.

    The optional "suplentes" segments (unused bench) are comparatively
    fragile -- a page can genuinely lack them -- so this never touches a row
    the DB marks did_not_play=true; an unused substitute's history is left
    alone even if this crawl's bench segment came back thin or missing."""
    fresh_all: dict[tuple[str, str], set[str]] = {}
    fresh_starters: dict[tuple[str, str], set[str]] = {}
    for r in new_rows:
        tid = r.get("team_id")
        if not tid:
            continue
        key = (r["match_id"], tid)
        fresh_all.setdefault(key, set()).add(r["player_id"])
        if r.get("is_starter"):
            fresh_starters.setdefault(key, set()).add(r["player_id"])
    keys = [k for k, s in fresh_starters.items() if len(s) >= 11]
    if not keys:
        return
    match_ids = sorted({mid for mid, _ in keys})
    inlist = ",".join(match_ids)
    existing = sb._rest(
        "GET",
        f"match_players?match_id=in.({inlist})&did_not_play=eq.false"
        "&select=match_id,team_id,player_id",
    ).json()
    old_played: dict[tuple[str, str], set[str]] = {}
    for r in existing:
        tid = r.get("team_id")
        if not tid:
            continue
        old_played.setdefault((r["match_id"], tid), set()).add(r["player_id"])
    for key in keys:
        stale = old_played.get(key, set()) - fresh_all.get(key, set())
        if not stale:
            continue
        mid, tid = key
        sb.delete("match_players",
                 f"match_id=eq.{mid}&team_id=eq.{tid}&player_id=in.({','.join(stale)})")


def write_games(sb: Supabase, games: list[dict], *,
                competition: dict | None, round_no: int | None,
                scraped_at: str | None, phase: str | None = None) -> None:
    """Upsert all entities and stats for a set of games (FK-safe order)."""
    games = [g for g in games if g and g.get("game_id")]
    if not games:
        return

    competition_id = None
    if competition:
        sb.upsert("competitions", [_competition_row(competition)], "id")
        competition_id = competition.get("id_edicao")

    teams, players, logos = _collect_entities(games)
    sb.upsert("teams", teams, "id")
    _persist_team_logos(sb, logos)
    sb.upsert("players", players, "id")

    match_rows = [_match_row(g, competition_id=competition_id,
                             round_no=round_no, scraped_at=scraped_at,
                             phase=phase)
                  for g in games]

    # Status moves forward only (scheduled -> live -> final): a stale crawl
    # must never revert a finished match back to live/scheduled. Exception:
    # a round fixture crawl that explicitly marks a game "scheduled" (zerozero's
    # class="vs" cell — the authoritative "not played yet" signal) is allowed to
    # correct a previously wrong "final" so future matches aren't stuck final.
    # Likewise, a live/single-match crawl carries no competition_id — preserve
    # the league already on the row so subscription routing survives.
    rank = {"scheduled": 0, "live": 1, "final": 2, "postponed": 1}
    existing = sb.match_existing([r["id"] for r in match_rows])
    for r in match_rows:
        prev = existing.get(r["id"]) or {}
        cur = prev.get("status")
        explicit_scheduled = r.get("status") == "scheduled" and round_no is not None
        if cur and rank.get(cur, 0) > rank.get(r["status"], 0) and not explicit_scheduled:
            r["status"] = cur
        if r.get("competition_id") is None and prev.get("competition_id"):
            r["competition_id"] = prev["competition_id"]
        # Never null out a known team id. National-team fixtures resolve their
        # ids from the head-to-head link by anchoring on the row's /equipa/
        # slugs; when those slugs differ enough that anchoring fails (e.g.
        # rd-congo vs rep-dem-congo) the crawl yields None — which must NOT
        # overwrite an id already established (the repair that recovered Congo/
        # Senegal/Tunisia would be undone on the next re-crawl otherwise).
        for side in ("home_team_id", "away_team_id"):
            if r.get(side) is None and prev.get(side):
                r[side] = prev[side]
        # Never null out a known round. A direct match-URL crawl and the live
        # watcher both pass round_no=None (they don't know the fixture number);
        # without this guard that None overwrites the real round, orphaning the
        # match. The subscriber then can't map it to a fixture and silently drops
        # it on the next import (this is how México–África do Sul disappeared).
        if r.get("round") is None and prev.get("round") is not None:
            r["round"] = prev["round"]

    sb.upsert("matches", match_rows, "id")

    # Replace event timeline rows BEFORE match_players. The subscriber dispatch
    # is enqueued by the match_players write trigger and build_match_event folds
    # match_events into each player's `events`; writing events first means the
    # very first live delivery already carries the per-minute timeline (no race
    # where the webhook fires before the events land). FK-safe: match_events
    # references matches/players/teams, all written above — not match_players.
    match_ids = [g["game_id"] for g in games if g.get("game_id")]
    if match_ids:
        for mid in match_ids:
            sb.delete("match_events", f"match_id=eq.{mid}")
        event_rows: list[dict] = []
        for g in games:
            event_rows.extend(_match_event_rows(g))
        if event_rows:
            sb.insert("match_events", event_rows)

    match_players: list[dict] = []
    for g in games:
        match_players.extend(_match_player_rows(g))
    sb.upsert("match_players", match_players, "match_id,player_id")
    _prune_stale_match_players(sb, match_players)


def _date_row(game: dict, *, competition_id: str | None, round_no: int | None,
              phase: str | None, prev: dict) -> dict:
    """Build a matches patch carrying only what a round-table-only crawl (one
    request, no match-page visit -- see write_match_dates) can responsibly
    claim: schedule fields. Deliberately omits status/score/minute/scraped_at
    so a "dates only" refresh can never stomp on data only a full crawl earns
    -- e.g. a round-table game already final also carries its score in the
    "result" cell, but that's not evidence of the fuller stuff (lineups,
    events) a full crawl records, so leaving status/score out entirely means
    the existing row (and the round-completion check in _decide_round) is
    untouched either way. Any field the round table didn't resolve this pass
    (kickoff_at is only set on a still-scheduled "vs" cell, never on a played
    "result" one) falls back to the existing value, mirroring write_games's
    "never null out a known id" guards."""
    row = {
        "id": game["game_id"],
        "competition_id": competition_id or prev.get("competition_id"),
        "round": round_no if round_no is not None else prev.get("round"),
        "played_on": game.get("date") or prev.get("played_on"),
        "url": game.get("url") or prev.get("url"),
        "home_team_id": (game.get("home_team") or {}).get("id")
                        or prev.get("home_team_id"),
        "away_team_id": (game.get("away_team") or {}).get("id")
                        or prev.get("away_team_id"),
        "kickoff_at": game.get("kickoff_at") or prev.get("kickoff_at"),
        "updated_at": _now(),
    }
    if phase is not None:
        row["phase"] = phase
    return row


def write_match_dates(sb: Supabase, games: list[dict], *,
                      competition: dict | None, round_no: int | None,
                      phase: str | None = None) -> int:
    """Upsert ONLY the scheduling fields (played_on/kickoff_at/team ids/round)
    for a round's games, from a single cheap fetch (crawler.get_fixture --
    the round table alone, no per-match page visits). Never touches
    status/score/minute/lineups/events, so it's safe to run far more often
    than a full round crawl (crawl_round): it exists purely to catch
    postponements and newly-published kickoff times fast. Returns the number
    of matches written."""
    games = [g for g in games if g and g.get("game_id")]
    if not games:
        return 0

    competition_id = None
    if competition:
        sb.upsert("competitions", [_competition_row(competition)], "id")
        competition_id = competition.get("id_edicao")

    # Round-table team dicts carry no logo, so _collect_entities' logo map is
    # always empty here -- teams get name+id only, never touching logo_url.
    teams, _players, _logos = _collect_entities(games)
    if teams:
        sb.upsert("teams", teams, "id")

    existing = sb.match_existing([g["game_id"] for g in games])
    rows = [_date_row(g, competition_id=competition_id, round_no=round_no,
                      phase=phase, prev=existing.get(g["game_id"]) or {})
            for g in games]
    sb.upsert("matches", rows, "id")
    return len(rows)


# ----------------------------------------------------------------------------
# crawl_runs lifecycle + orchestration
# ----------------------------------------------------------------------------


def _begin_run(sb: Supabase, *, run_id: int | None, trigger: str, kind: str,
               target: str, github_run_id: str | None,
               source: str = "zerozero") -> int | None:
    patch = {"status": "running", "started_at": _now(), "last_seen_at": _now(),
             "kind": kind, "target": target, "trigger": trigger,
             "github_run_id": github_run_id, "source": source}
    if run_id is not None:
        sb.update("crawl_runs", f"id=eq.{run_id}", patch)
        return run_id
    row = sb.insert_returning("crawl_runs", {**patch, "created_at": _now()})
    return row.get("id")


def _finish_run(sb: Supabase, run_id: int | None, *, status: str,
                games_count: int | None = None, error: str | None = None) -> None:
    if run_id is None:
        return
    sb.update("crawl_runs", f"id=eq.{run_id}", {
        "status": status, "finished_at": _now(),
        "games_count": games_count, "error": error,
    })


def _maybe_fetch_reporter(game: dict, *, github_run_id: str | None,
                          delay: float) -> None:
    """After a *finished* single-match crawl, fetch A Bola reporter ratings too.
    Only a match the crawler reports as 'final' is rated -- a scheduled game has
    no score and a live one has no completed crónica yet, so chaining a reporter
    fetch for either just queues a run that finds nothing. parse_game_status
    already distinguishes scheduled/live/final from the static page. Failures are
    logged, never fatal -- the match sync already succeeded and the reporter fetch
    records its own crawl_runs row."""
    if game.get("status") != "final":
        return  # not finished -> nothing for A Bola to have rated yet
    try:
        import reporter_sync  # lazy: reporter_sync imports sync (circular)
        reporter_sync.run(game["game_id"], run_id=None,
                          github_run_id=github_run_id, delay=delay)
    except Exception as err:  # noqa: BLE001
        print(f"  ! reporter auto-fetch failed: {err}", file=sys.stderr)


def _maybe_fetch_round_reporters(games: list[dict], *, round_no: int | None,
                                 github_run_id: str | None, delay: float) -> None:
    """After a round crawl, batch-fetch A Bola reporter ratings for the finished
    games (one collect_cronicas pass). Non-fatal; records its own reporter run.
    run_round() filters to finished games, so passing the whole round is fine."""
    try:
        import reporter_sync  # lazy: reporter_sync imports sync (circular)
        reporter_sync.run_round(games, round_no=round_no, run_id=None,
                                github_run_id=github_run_id, delay=delay)
    except Exception as err:  # noqa: BLE001
        print(f"  ! reporter round auto-fetch failed: {err}", file=sys.stderr)


def _rounds_ending(sb: Supabase, comp_ids: list[str], now: datetime) -> list[dict]:
    """Rounds whose LAST match kicked off within the past ROUND_END_WINDOW_HOURS,
    i.e. rounds Liga Lendária is about to close. Each item carries the round's
    matches (id, url, status, kickoff_at, scraped_at) and its `last_kickoff`.
    A round with a match that has no kickoff or is postponed isn't ending: LLP
    only closes a round once every match in it is played."""
    if not comp_ids:
        return []
    lo = now - timedelta(hours=ROUND_END_WINDOW_HOURS)
    recent = sb._rest("GET", "matches", params=[
        ("select", "competition_id,round"),
        ("competition_id", f"in.({','.join(comp_ids)})"),
        ("round", "not.is.null"),
        ("and", f"(kickoff_at.gte.{lo.isoformat()},kickoff_at.lte.{now.isoformat()})"),
    ]).json()
    out = []
    for comp_id, round_no in sorted({(r["competition_id"], r["round"]) for r in recent}):
        rows = sb._rest("GET", "matches", params=[
            ("select", "id,url,status,kickoff_at,scraped_at"),
            ("competition_id", f"eq.{comp_id}"),
            ("round", f"eq.{round_no}"),
        ]).json()
        kickoffs = [_parse_iso(r.get("kickoff_at")) for r in rows]
        if not rows or None in kickoffs \
                or any(r.get("status") == "postponed" for r in rows):
            continue
        last = max(kickoffs)
        if lo <= last <= now:
            out.append({"competition_id": comp_id, "round": round_no,
                        "last_kickoff": last, "matches": rows})
    return out


def _round_end_recrawls(rounds: list[dict]) -> list[dict]:
    """The finished matches of each ending round that zerozero hasn't been
    re-read for since the round's last kickoff (one re-crawl each: the crawl
    moves scraped_at past that kickoff). The last match itself is still live."""
    due = []
    for rd in rounds:
        last = rd["last_kickoff"]
        for m in rd["matches"]:
            ko = _parse_iso(m.get("kickoff_at"))
            scraped = _parse_iso(m.get("scraped_at"))
            if m.get("status") == "final" and m.get("url") and ko and ko < last \
                    and (scraped is None or scraped < last):
                due.append(m)
    return due


def reporter_recheck_due(sb: Supabase, competition_id: str,
                         now: datetime | None = None) -> list[str]:
    """Matches whose reporter page is worth reading ONE more time: ratings were
    found for both sides (otherwise the gap-fill keeps retrying it anyway), a
    player who actually played still has no score, and the last fetch predates
    a re-check point -- REPORTER_RECHECK_AFTER_HOURS after kickoff, or the last
    kickoff of a round that's about to close. Fetching moves fetched_at past
    that point, so each re-check happens once."""
    now = now or datetime.now(timezone.utc)
    # match id -> the instant its last fetch must postdate
    checkpoint: dict[str, datetime] = {}
    lo = now - timedelta(days=REPORTER_SWEEP_MAX_AGE_DAYS)
    hi = now - timedelta(hours=REPORTER_RECHECK_AFTER_HOURS)
    for m in sb._rest("GET", "matches", params=[
        ("select", "id,kickoff_at"),
        ("competition_id", f"eq.{competition_id}"),
        ("status", "eq.final"),
        ("and", f"(kickoff_at.gte.{lo.isoformat()},kickoff_at.lte.{hi.isoformat()})"),
    ]).json():
        ko = _parse_iso(m.get("kickoff_at"))
        if ko:
            checkpoint[m["id"]] = ko + timedelta(hours=REPORTER_RECHECK_AFTER_HOURS)
    for rd in _rounds_ending(sb, [competition_id], now):
        last = rd["last_kickoff"]
        for m in rd["matches"]:
            ko = _parse_iso(m.get("kickoff_at"))
            if m.get("status") == "final" and ko and ko < last:
                checkpoint[m["id"]] = max(checkpoint.get(m["id"], last), last)
    if not checkpoint:
        return []

    gaps = {r["match_id"] for r in sb._rest(
        "GET",
        f"match_players?match_id=in.({','.join(checkpoint)})"
        "&reporter_linked=eq.false&did_not_play=eq.false"
        "&or=(is_starter.eq.true,entered_min.not.is.null)&select=match_id",
    ).json()}
    if not gaps:
        return []
    due = []
    for link in sb._rest(
        "GET",
        f"matches_reporter_link?match_id=in.({','.join(sorted(gaps))})"
        "&select=match_id,fetched_at,home_ratings,away_ratings",
    ).json():
        if not (link.get("home_ratings") and link.get("away_ratings")):
            continue  # one side or nothing yet: the gap-fill retries it
        fetched = _parse_iso(link.get("fetched_at"))
        if fetched is None or fetched < checkpoint[link["match_id"]]:
            due.append(link["match_id"])
    return sorted(due)


def _fetch_missing_reporters(sb: Supabase, competition_id: str, *,
                              github_run_id: str | None, delay: float) -> int:
    """Fetch reporter scores for any finished match in this competition that
    still has unlinked players. Runs after a manual crawl so predraft games
    (and any other gaps) get filled in automatically. Also runs the one-off
    re-checks of reporter_recheck_due, which never let a re-fetch replace a
    side's ratings with fewer. Returns the number of matches it attempted to
    fetch (0 when nothing was missing)."""
    try:
        match_ids = sb.unscored_finished_matches(competition_id)
    except Exception as err:  # noqa: BLE001
        print(f"  ! reporter gap-fill scan failed: {err}", file=sys.stderr)
        match_ids = []
    try:
        recheck = [m for m in reporter_recheck_due(sb, competition_id)
                   if m not in match_ids]
    except Exception as err:  # noqa: BLE001
        print(f"  ! reporter re-check scan failed: {err}", file=sys.stderr)
        recheck = []
    if not match_ids and not recheck:
        return 0
    import reporter_sync  # lazy: reporter_sync imports sync (circular)
    if match_ids:
        print(f"  reporter gap-fill: {len(match_ids)} match(es) with missing scores",
              file=sys.stderr)
    for mid in match_ids:
        try:
            reporter_sync.run(mid, run_id=None, github_run_id=github_run_id,
                              delay=delay)
        except Exception as err:  # noqa: BLE001
            print(f"  ! reporter gap-fill failed for {mid}: {err}", file=sys.stderr)
    if recheck:
        print(f"  reporter re-check: {len(recheck)} match(es) still missing a "
              "player's score", file=sys.stderr)
    for mid in recheck:
        try:
            reporter_sync.run(mid, run_id=None, github_run_id=github_run_id,
                              delay=delay, keep_fuller=True)
        except Exception as err:  # noqa: BLE001
            print(f"  ! reporter re-check failed for {mid}: {err}", file=sys.stderr)
    return len(match_ids) + len(recheck)


def _hand_live_to_watcher(sb: Supabase, game: dict) -> None:
    """A single-match crawl can only guess the state from the kickoff time (the
    page has no static finished marker), so within ~150 min of kickoff it writes
    'live' — and nothing ever re-crawled it, leaving the match stuck live forever
    (Nacional-Académico, 2026-11-08). Flag it for the live watcher instead: the
    kickoff cron starts the daemon for any watch=true non-final match, and the
    daemon finalizes it from the feed (state=1) or, once the row is gone, from
    the match page itself."""
    gid = game.get("game_id")
    if not gid or game.get("status") != "live":
        return
    try:
        row = sb.match_existing([gid]).get(gid) or {}
        if row.get("status") == "live":
            sb.set_watch(gid, True)
            print(f"  {gid} still live — handed to the live watcher.",
                  file=sys.stderr)
    except Exception as err:  # noqa: BLE001 - never fail the crawl over this
        print(f"  ! could not flag {gid} for watching: {err}", file=sys.stderr)


def run(*, jornada: int | None, match_url: str | None, run_id: int | None,
        trigger: str, github_run_id: str | None, delay: float,
        competition_url: str | None = None) -> dict:
    sb = Supabase()
    kind = "match" if match_url else "round"
    target = match_url if match_url else str(jornada if jornada is not None else "current")

    run_id = _begin_run(sb, run_id=run_id, trigger=trigger, kind=kind,
                        target=target, github_run_id=github_run_id)
    try:
        if match_url:
            # A single match may be any competition (not necessarily Liga
            # Portugal), so don't tag it with the Liga edition.
            jobstatus.report(f"Crawling match {match_url}")
            game = crawler.get_match(match_url, delay=delay)
            games = [game]
            round_no = None
            scraped_at = _now()
            competition = None
        else:
            jobstatus.report("Resolving competition")
            competition = crawler.get_competition(
                competition_url or crawler.COMPETITION_URL, delay=delay)
            data = crawler.crawl_round(jornada=jornada, competition=competition,
                                       delay=delay)
            games = data["games"]
            round_no = data["round"]
            scraped_at = data.get("scraped_at")

        jobstatus.report(f"Writing {len(games)} game(s) to the database")
        write_games(sb, games, competition=competition, round_no=round_no,
                    scraped_at=scraped_at)
        if match_url:
            _hand_live_to_watcher(sb, games[0])
        _finish_run(sb, run_id, status="success", games_count=len(games))
        jobstatus.done("success",
                       message=f"Synced {len(games)} game(s) (round {round_no}).")
        print(f"Synced {len(games)} game(s). crawl_run #{run_id}",
              file=sys.stderr)

        # Chain the A Bola reporter fetch onto manual (dashboard) crawls, for the
        # finished games. Its own crawl_runs row(s); never fails the stats sync.
        # Only on manual: scheduled crawls run often and ratings appear hours
        # post-match. The live watcher uses write_games directly, so it's exempt.
        if trigger == "manual":
            if match_url:
                # Only chain reporter work for a *finished* single match. A
                # scheduled or still-live match has no A Bola ratings to pull
                # yet, so skip both the direct fetch and the comp gap-fill rather
                # than queue reporter runs that find nothing.
                if games and games[0].get("status") == "final":
                    _maybe_fetch_reporter(games[0], github_run_id=github_run_id,
                                          delay=delay)
                    existing = sb.match_existing([games[0].get("game_id", "")])
                    comp_id = next(iter(existing.values()), {}).get("competition_id")
                    if comp_id:
                        _fetch_missing_reporters(sb, comp_id,
                                                 github_run_id=github_run_id,
                                                 delay=delay)
            else:
                _maybe_fetch_round_reporters(games, round_no=round_no,
                                             github_run_id=github_run_id,
                                             delay=delay)
                # Gap-fill: fetch reporter scores for any finished match in this
                # competition that still has unlinked players (e.g. predraft).
                comp_id = competition["id_edicao"] if competition else None
                if comp_id:
                    _fetch_missing_reporters(sb, comp_id,
                                             github_run_id=github_run_id,
                                             delay=delay)
        return {"run_id": run_id, "games": len(games)}
    except Exception as err:  # noqa: BLE001
        _finish_run(sb, run_id, status="error", error=str(err)[:2000])
        jobstatus.done("error", message=str(err))
        print(f"ERROR in crawl_run #{run_id}: {err}", file=sys.stderr)
        raise


def run_dates(*, jornada: int | None, run_id: int | None, trigger: str,
              github_run_id: str | None, delay: float,
              competition_url: str | None = None) -> dict:
    """Entry point behind the round backoffice page's "Refresh dates" button:
    refresh one round's played_on/kickoff_at only (one HTTP request -- the
    round table -- no match-page visits, no score/status/lineup changes).
    See write_match_dates for what it does and doesn't touch."""
    sb = Supabase()
    target = str(jornada if jornada is not None else "current")
    run_id = _begin_run(sb, run_id=run_id, trigger=trigger, kind="dates",
                        target=target, github_run_id=github_run_id)
    try:
        jobstatus.report("Resolving competition")
        session = crawler.new_session()
        competition = crawler.get_competition(
            competition_url or crawler.COMPETITION_URL, session=session,
            delay=delay)
        if jornada is None:
            jornada = competition["current_round"]
        jobstatus.report(f"Refreshing round {jornada} dates")
        fixture = crawler.get_fixture(competition, jornada, session=session,
                                      delay=delay)
        n = write_match_dates(sb, fixture["games"], competition=competition,
                              round_no=fixture["round"])
        _finish_run(sb, run_id, status="success", games_count=n)
        jobstatus.done("success",
                       message=f"Refreshed {n} date(s) (round {fixture['round']}).")
        print(f"Refreshed {n} date(s). crawl_run #{run_id}", file=sys.stderr)
        return {"run_id": run_id, "games": n}
    except Exception as err:  # noqa: BLE001
        _finish_run(sb, run_id, status="error", error=str(err)[:2000])
        jobstatus.done("error", message=str(err))
        print(f"ERROR in dates crawl_run #{run_id}: {err}", file=sys.stderr)
        raise


def run_backfill(*, competition_url: str, run_id: int | None, trigger: str,
                 github_run_id: str | None, delay: float,
                 force: bool = False) -> dict:
    """Crawl & sync every round of a competition that isn't already complete.

    Reads the competition landing page once to discover all rounds, then crawls
    each round that is missing from the DB or still has a non-'final' game,
    skipping rounds whose games are all final (unless ``force``). This is the
    entry point for backfilling a league when a subscriber first asks for it.
    """
    sb = Supabase()
    comp = crawler.get_competition(competition_url, delay=delay)
    comp_id = comp.get("id_edicao")
    label = comp.get("slug") or comp.get("name") or competition_url

    run_id = _begin_run(sb, run_id=run_id, trigger=trigger, kind="backfill",
                        target=str(label), github_run_id=github_run_id)
    try:
        # Persist the competition up front so an attempted league always shows
        # up (with its metadata) even if no rounds yield games this run -- e.g.
        # a future-only schedule, or a format the fixture parser can't read yet.
        # write_games() also upserts it per round, but it bails on empty games.
        if comp_id:
            sb.upsert("competitions", [_competition_row(comp)], "id")
            # A manual backfill is an explicit "keep this league fresh" signal:
            # re-arm the scheduled sweep in case a prior season-complete sweep
            # had deactivated this same edition.
            sb.set_crawl_active(comp_id, True)

        existing = sb.competition_rounds_status(comp_id) if comp_id else {}
        all_rounds = comp.get("rounds") or []

        def needs(rd: int) -> bool:
            if force:
                return True
            statuses = existing.get(rd)
            if not statuses:
                return True  # never crawled -> capture the schedule
            return any(s != "final" for s in statuses)  # still open -> refresh

        todo = [rd for rd in all_rounds if needs(rd)]
        print(f"Backfill '{label}' (edition {comp_id}): {len(all_rounds)} round(s), "
              f"{len(todo)} to crawl, {len(all_rounds) - len(todo)} already final.",
              file=sys.stderr)

        # Chain A Bola reporter ratings for finished games, just like a manual
        # round crawl. A Bola only covers the Portuguese top flight, so skip the
        # reporter pass for other leagues (it would only log empty runs).
        fetch_reporters = comp.get("slug") == COMPETITION_SLUG
        if not fetch_reporters and todo:
            print(f"  (reporter ratings skipped: A Bola covers "
                  f"'{COMPETITION_SLUG}', not '{comp.get('slug')}')",
                  file=sys.stderr)

        total_games = 0
        crawled_rounds = 0
        for n, rd in enumerate(todo, 1):
            jobstatus.report(f"Backfill {label}: round {rd}",
                             current=n, total=len(todo))
            try:
                data = crawler.crawl_round(jornada=rd, competition=comp,
                                           delay=delay)
            except Exception as err:  # noqa: BLE001 - skip a bad round, keep going
                print(f"  ! round {rd} failed: {err}", file=sys.stderr)
                continue
            games = data["games"]
            write_games(sb, games, competition=comp, round_no=data["round"],
                        scraped_at=data.get("scraped_at"))
            total_games += len(games)
            crawled_rounds += 1
            print(f"  round {rd}: synced {len(games)} game(s).", file=sys.stderr)

            # Only when there's a finished game to rate (skip future rounds).
            if fetch_reporters and any(
                (g.get("result") or {}).get("home") is not None
                and (g.get("result") or {}).get("away") is not None
                for g in games
            ):
                _maybe_fetch_round_reporters(games, round_no=data["round"],
                                             github_run_id=github_run_id,
                                             delay=delay)

        # Knockout/cup phases (Oitavos, Quartos, Final, ...). They aren't
        # numbered jornadas; map each to a round number continuing after the
        # group stage and store its readable name in matches.phase. Empty for a
        # plain league, so this whole block is a no-op there.
        group_max = max(all_rounds) if all_rounds else 0
        knockouts = [p for p in (comp.get("phases") or [])
                     if p.get("fase") and p["fase"] != comp.get("fase")]
        for idx, ph in enumerate(knockouts, 1):
            rd = group_max + idx
            if not needs(rd):
                continue
            jobstatus.report(f"Backfill {label}: {ph['name']}")
            try:
                data = crawler.crawl_phase(comp, ph["fase"], round_no=rd,
                                           phase_name=ph["name"], delay=delay)
            except Exception as err:  # noqa: BLE001 - skip a bad phase, keep going
                print(f"  ! phase {ph['name']} failed: {err}", file=sys.stderr)
                continue
            games = data["games"]
            write_games(sb, games, competition=comp, round_no=rd,
                        scraped_at=data.get("scraped_at"), phase=ph["name"])
            total_games += len(games)
            crawled_rounds += 1
            print(f"  {ph['name']} (round {rd}): synced {len(games)} game(s).",
                  file=sys.stderr)

            if fetch_reporters and any(
                (g.get("result") or {}).get("home") is not None
                and (g.get("result") or {}).get("away") is not None
                for g in games
            ):
                _maybe_fetch_round_reporters(games, round_no=rd,
                                             github_run_id=github_run_id,
                                             delay=delay)

        _finish_run(sb, run_id, status="success", games_count=total_games)
        jobstatus.done("success", message=f"Backfilled {crawled_rounds} round(s), "
                       f"{total_games} game(s).")
        print(f"Backfill done: {total_games} game(s) across {crawled_rounds} "
              f"round(s). crawl_run #{run_id}", file=sys.stderr)
        return {"run_id": run_id, "rounds": crawled_rounds, "games": total_games}
    except Exception as err:  # noqa: BLE001
        _finish_run(sb, run_id, status="error", error=str(err)[:2000])
        jobstatus.done("error", message=str(err))
        print(f"ERROR in backfill crawl_run #{run_id}: {err}", file=sys.stderr)
        raise


# ----------------------------------------------------------------------------
# Scheduled multi-league sweep
# ----------------------------------------------------------------------------
#
# The 6-hourly cron used to crawl one hardcoded league's current round every
# time, re-scraping unchanged fixtures (and every match page they route through)
# even when nothing could have changed. Instead, sweep every active competition
# and only crawl a round that actually needs an update:
#   - SKIP if the current round's games are all scheduled, in the future, and
#     already carry a precise kickoff_at (nothing to refine until one starts).
#   - CRAWL if a kickoff time is still unknown (date-only), a game is live, or a
#     kickoff is due/past (results to capture), or the round isn't captured yet.
#   - DEACTIVATE (and stop sweeping) once the season is complete (all rounds
#     final). A manual backfill re-activates the league.

_SKIP, _CRAWL, _CRAWL_PHASE, _DEACTIVATE = "skip", "crawl", "crawl_phase", "deactivate"


def _parse_iso(value: str | None) -> datetime | None:
    """Parse a stored ISO timestamp to an aware UTC datetime (None on failure).
    A naive value is assumed UTC so comparisons against now() never crash."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _knockout_todo(status_map: dict, comp: dict) -> list[dict]:
    """Knockout/cup phases (comp['phases']) the sweep should crawl now, each
    tagged with the synthetic round number they map to (continues after the
    group jornadas, same mapping run_backfill uses). Empty for a plain league
    or once every phase is complete.

    At most two phases: the first not-yet-final one, plus the next phase but
    only once the current one has produced at least one final result — that's
    the moment zerozero starts filling in the next round's pairings. Later
    phases (semis, final placeholders) stay untouched until their predecessor
    starts finishing, so a cup competition never burns crawls on empty
    bracket pages."""
    knockouts = [p for p in (comp.get("phases") or [])
                 if p.get("fase") and p["fase"] != comp.get("fase")]
    if not knockouts:
        return []
    all_rounds = comp.get("rounds") or []
    group_max = max(all_rounds) if all_rounds else 0
    todo = []
    for idx, ph in enumerate(knockouts, 1):
        rd = group_max + idx
        statuses = status_map.get(rd)
        if not statuses or any(s != "final" for s in statuses):
            todo.append({**ph, "round_no": rd})
    if len(todo) > 1:
        head_statuses = status_map.get(todo[0]["round_no"]) or []
        lookahead = 2 if any(s == "final" for s in head_statuses) else 1
        todo = todo[:lookahead]
    return todo


def _decide_round(sb: Supabase, comp_id: str,
                  comp: dict) -> tuple[str, int | list[dict] | None, str]:
    """Decide what the sweep should do for one competition: (_SKIP|_CRAWL|
    _CRAWL_PHASE|_DEACTIVATE, target, human reason). ``target`` is a round
    number, except for _CRAWL_PHASE where it's a list of phase dicts ({fase,
    name, round_no}). Reads only the DB (the cheap landing page was already
    fetched to get current_round/rounds/phases)."""
    cr = comp.get("current_round")
    rounds = comp.get("rounds") or []
    is_last = bool(rounds) and cr is not None and cr >= max(rounds)

    if cr is None:
        return (_CRAWL, None, "no current round resolved")

    games = sb.round_status(comp_id, cr)
    if not games:
        return (_CRAWL, cr, f"round {cr} not captured yet")

    non_final = [g for g in games if g.get("status") != "final"]
    if non_final:
        if any(g.get("status") == "live" for g in non_final):
            return (_CRAWL, cr, f"round {cr} has live game(s)")
        now = datetime.now(timezone.utc)
        known_future = all(
            (ko := _parse_iso(g.get("kickoff_at"))) is not None and ko > now
            for g in non_final)
        if known_future:
            return (_SKIP, cr,
                    f"round {cr}: all {len(non_final)} kickoff(s) known & upcoming")
        return (_CRAWL, cr, f"round {cr}: kickoff unknown or a match is due")

    # Current round fully final. If any earlier round still has an open game
    # (e.g. a postponed fixture), refresh that one; otherwise check knockout
    # phases before deciding the competition is done.
    status_map = sb.competition_rounds_status(comp_id)
    open_rounds = sorted(
        rd for rd, statuses in status_map.items()
        if any(s != "final" for s in statuses))
    if open_rounds:
        return (_CRAWL, open_rounds[0], f"round {open_rounds[0]} still open")

    # Knockout/cup phases (Oitavos, Quartos, Final, ...) aren't numbered
    # jornadas, so they never show up in `rounds`/`open_rounds` above -- a cup
    # competition would otherwise look "finished" the moment its group stage
    # wraps up and get deactivated before the bracket was ever crawled.
    knockout_todo = _knockout_todo(status_map, comp)
    if knockout_todo:
        names = ", ".join(p["name"] for p in knockout_todo)
        return (_CRAWL_PHASE, knockout_todo, f"phase(s) '{names}' need update")

    if is_last:
        return (_DEACTIVATE, cr, "season complete (all rounds final)")
    return (_CRAWL, cr, f"round {cr} final but not last; advancing")


def _reporter_covered(sb: Supabase, comp_id: str | None, slug: str | None) -> bool:
    """Whether this competition has a reporter-rating source that actually covers
    it, so the sweep only runs the (per-match) reporter fetch where it will find
    something. Goal.com needs a configured fixtures URL; A Bola covers only the
    Portuguese top flight."""
    try:
        import providers  # lazy
        import reporter_sync  # lazy: reporter_sync imports sync (circular)
        cfg = reporter_sync._competition_cfg(sb, comp_id)
        src = (cfg.get("rating_source") or providers.ABOLA).upper()
        if src == providers.GOAL:
            return bool(cfg.get("goal_fixtures_url"))
        if src == providers.ABOLA:
            return slug == COMPETITION_SLUG
        return False
    except Exception:  # noqa: BLE001 - default to today's A Bola coverage
        return slug == COMPETITION_SLUG


def _scheduled_crawl_league(sb: Supabase, comp: dict, round_no: int, *,
                            slug: str | None, comp_id: str | None,
                            github_run_id: str | None, delay: float) -> int:
    """Crawl & sync one round of one league for the scheduled sweep, logging its
    own crawl_runs row. Chains the reporter gap-fill (covered leagues only).
    Returns the number of games synced."""
    run_id = _begin_run(sb, run_id=None, trigger="schedule", kind="round",
                        target=str(round_no), github_run_id=github_run_id)
    try:
        session = crawler.new_session()
        fixture = crawler.get_fixture(comp, round_no, session=session, delay=delay)

        # Skip games already final, or future games with a known precise kickoff.
        db_status = {r["id"]: r for r in sb.round_status(comp_id, round_no)
                     } if comp_id else {}
        now = datetime.now(timezone.utc)
        needed: list[dict] = []
        skipped_slugs: list[str] = []
        for g in fixture["games"]:
            row = db_status.get(g.get("game_id", ""))
            if row:
                status = row.get("status")
                ko = _parse_iso(row.get("kickoff_at"))
                if status == "final" or (status != "live" and ko and ko > now):
                    skipped_slugs.append(g.get("slug", g["url"]))
                    continue
            needed.append(g)
        if skipped_slugs:
            print(f"    skipping {len(skipped_slugs)} future game(s) with known "
                  f"kickoff: {', '.join(skipped_slugs)}", file=sys.stderr)

        scraped_at = datetime.now(timezone.utc).isoformat()
        games = crawler._crawl_fixture_games(
            session, {**fixture, "games": needed},
            progress_label=f"Round {fixture['round']}", delay=delay)
        write_games(sb, games, competition=comp, round_no=fixture["round"],
                    scraped_at=scraped_at)
        _finish_run(sb, run_id, status="success", games_count=len(games))
        print(f"    round {fixture['round']}: synced {len(games)} game(s). "
              f"crawl_run #{run_id}", file=sys.stderr)
        # Reporter ratings for any finished game that still lacks them (the
        # gap-fill only touches unscored finished matches, so re-crawls of a
        # round across a matchday don't re-scrape already-rated games).
        if comp_id and _reporter_covered(sb, comp_id, slug):
            _fetch_missing_reporters(sb, comp_id, github_run_id=github_run_id,
                                     delay=delay)
        return len(games)
    except Exception as err:  # noqa: BLE001
        _finish_run(sb, run_id, status="error", error=str(err)[:2000])
        print(f"ERROR in scheduled crawl_run #{run_id}: {err}", file=sys.stderr)
        raise


def _scheduled_crawl_phase(sb: Supabase, comp: dict, phase: dict, *,
                           slug: str | None, comp_id: str | None,
                           github_run_id: str | None, delay: float) -> int:
    """Crawl & sync one knockout phase for the scheduled sweep, logging its own
    crawl_runs row. Mirrors _scheduled_crawl_league but addresses a phase
    (fase, with no jornada) instead of a numbered round, tagging each game
    with its phase name (matches.phase) via the synthetic round number
    _knockout_todo mapped it to."""
    round_no = phase["round_no"]
    run_id = _begin_run(sb, run_id=None, trigger="schedule", kind="phase",
                        target=phase["name"], github_run_id=github_run_id)
    try:
        data = crawler.crawl_phase(comp, phase["fase"], round_no=round_no,
                                   phase_name=phase["name"], delay=delay)
        games = data["games"]
        write_games(sb, games, competition=comp, round_no=round_no,
                    scraped_at=data.get("scraped_at"), phase=phase["name"])
        _finish_run(sb, run_id, status="success", games_count=len(games))
        print(f"    {phase['name']} (round {round_no}): synced {len(games)} "
              f"game(s). crawl_run #{run_id}", file=sys.stderr)
        if comp_id and _reporter_covered(sb, comp_id, slug):
            _fetch_missing_reporters(sb, comp_id, github_run_id=github_run_id,
                                     delay=delay)
        return len(games)
    except Exception as err:  # noqa: BLE001
        _finish_run(sb, run_id, status="error", error=str(err)[:2000])
        print(f"ERROR in scheduled crawl_run #{run_id}: {err}", file=sys.stderr)
        raise


def run_scheduled(*, github_run_id: str | None, delay: float) -> dict:
    """Sweep every active competition: crawl the rounds that need an update, skip
    the rest, and deactivate finished leagues. This is the scheduled (cron)
    entry point; manual/dispatch runs still go through run()/run_backfill()."""
    sb = Supabase()
    comps = sb.active_competitions()
    print(f"Scheduled sweep: {len(comps)} active competition(s).", file=sys.stderr)

    crawled = skipped = deactivated = failed = 0
    for c in comps:
        comp_id = c.get("id")
        slug = c.get("slug")
        name = c.get("name") or slug or comp_id or "?"
        url = _competition_url(slug) or crawler.COMPETITION_URL
        try:
            comp = crawler.get_competition(url, delay=delay)
        except Exception as err:  # noqa: BLE001 - one bad league must not stop others
            failed += 1
            print(f"  ! {name}: competition page failed: {err}", file=sys.stderr)
            continue

        try:
            action, target, reason = _decide_round(sb, comp_id, comp)
        except Exception as err:  # noqa: BLE001
            failed += 1
            print(f"  ! {name}: decision failed: {err}", file=sys.stderr)
            continue

        if action == _SKIP:
            skipped += 1
            print(f"  - {name}: skip ({reason})", file=sys.stderr)
            continue
        if action == _DEACTIVATE:
            sb.set_crawl_active(comp_id, False)
            deactivated += 1
            print(f"  x {name}: deactivated ({reason})", file=sys.stderr)
            continue
        if action == _CRAWL_PHASE:
            # Usually one phase; two while the current phase is mid-play (the
            # look-ahead keeps next-round pairings fresh as results land).
            ok = 0
            for phase in target:
                jobstatus.report(f"{name}: crawl phase {phase['name']}")
                print(f"  > {name}: crawl phase '{phase['name']}' "
                      f"(round {phase['round_no']}) ({reason})", file=sys.stderr)
                try:
                    _scheduled_crawl_phase(sb, comp, phase, slug=slug,
                                           comp_id=comp_id,
                                           github_run_id=github_run_id,
                                           delay=delay)
                    ok += 1
                except Exception as err:  # noqa: BLE001 - keep sweeping the other leagues
                    failed += 1
                    print(f"  ! {name}: phase crawl failed: {err}",
                          file=sys.stderr)
            if ok:
                crawled += 1
            continue

        jobstatus.report(f"{name}: crawl round {target}")
        print(f"  > {name}: crawl round {target} ({reason})", file=sys.stderr)
        try:
            _scheduled_crawl_league(sb, comp, target, slug=slug, comp_id=comp_id,
                                    github_run_id=github_run_id, delay=delay)
            crawled += 1
        except Exception as err:  # noqa: BLE001 - keep sweeping the other leagues
            failed += 1
            print(f"  ! {name}: crawl failed: {err}", file=sys.stderr)
            continue

        # Proactively fetch kickoff times for upcoming rounds that are in the
        # DB but still have null kickoff_at. Scan ascending (nearest first) and
        # stop the moment a crawl yields no dates — further rounds are even
        # less likely to have them yet.
        if comp_id:
            # Restrict to actual jornada rounds: knockout phases also live in
            # this status map (keyed by their synthetic round number), but
            # they must go through _scheduled_crawl_phase (a different URL
            # shape: ?fase=N, no jornada_in), not _scheduled_crawl_league.
            jornada_rounds = set(comp.get("rounds") or [])
            status_map = sb.competition_rounds_status(comp_id)
            open_rounds = sorted(
                rd for rd, statuses in status_map.items()
                if rd != target and rd in jornada_rounds
                and any(s != "final" for s in statuses))
            upcoming = [
                rd for rd in open_rounds
                if all(r.get("kickoff_at") is None
                       for r in sb.round_status(comp_id, rd))
            ]
            for rd in upcoming:
                print(f"  > {name}: prefetch kickoffs round {rd}", file=sys.stderr)
                try:
                    _scheduled_crawl_league(sb, comp, rd, slug=slug, comp_id=comp_id,
                                            github_run_id=github_run_id, delay=delay)
                    crawled += 1
                    # Check if we got any dates; if not, stop looking further.
                    got_dates = any(
                        r.get("kickoff_at") is not None
                        for r in sb.round_status(comp_id, rd)
                    )
                    if not got_dates:
                        print(f"    no dates yet for round {rd} — stopping lookahead",
                              file=sys.stderr)
                        break
                except Exception as err:  # noqa: BLE001
                    print(f"  ! {name}: prefetch round {rd} failed: {err}",
                          file=sys.stderr)
                    break

    summary = (f"Sweep done: {crawled} crawled, {skipped} skipped, "
               f"{deactivated} deactivated, {failed} failed.")
    print(summary, file=sys.stderr)
    jobstatus.done("success", message=summary)
    return {"crawled": crawled, "skipped": skipped,
            "deactivated": deactivated, "failed": failed}


def _dates_sweep_round(sb: Supabase, comp: dict, round_no: int, *,
                       session: requests.Session, github_run_id: str | None,
                       delay: float) -> int:
    """Refresh one round's dates only (write_match_dates), logging its own
    crawl_runs row. Shared by the daily dates sweep below; the manual
    "Refresh dates" button goes through run_dates instead (its own crawl_runs
    row keyed off the run the website pre-creates)."""
    run_id = _begin_run(sb, run_id=None, trigger="schedule", kind="dates",
                        target=str(round_no), github_run_id=github_run_id)
    try:
        fixture = crawler.get_fixture(comp, round_no, session=session, delay=delay)
        n = write_match_dates(sb, fixture["games"], competition=comp,
                              round_no=fixture["round"])
        _finish_run(sb, run_id, status="success", games_count=n)
        print(f"    round {fixture['round']}: refreshed {n} date(s). "
              f"crawl_run #{run_id}", file=sys.stderr)
        return n
    except Exception as err:  # noqa: BLE001
        _finish_run(sb, run_id, status="error", error=str(err)[:2000])
        print(f"ERROR in dates crawl_run #{run_id}: {err}", file=sys.stderr)
        raise


def run_dates_sweep(*, github_run_id: str | None, delay: float) -> dict:
    """Daily cron: refresh fixture dates only (played_on/kickoff_at -- no
    scores/status/lineups) for the current round + next 2 rounds of every
    active competition. Each round costs one HTTP request (the round table
    alone, via crawler.get_fixture -- no per-match page visits), so unlike the
    6-hourly full sweep (run_scheduled) this is cheap enough to hit every
    active league daily and catch postponements or newly-published kickoff
    times well before the full sweep's next tick would."""
    sb = Supabase()
    comps = sb.active_competitions()
    print(f"Dates sweep: {len(comps)} active competition(s).", file=sys.stderr)

    refreshed = failed = 0
    for c in comps:
        comp_id = c.get("id")
        slug = c.get("slug")
        name = c.get("name") or slug or comp_id or "?"
        url = _competition_url(slug) or crawler.COMPETITION_URL
        session = crawler.new_session()
        try:
            comp = crawler.get_competition(url, session=session, delay=delay)
        except Exception as err:  # noqa: BLE001 - one bad league must not stop others
            failed += 1
            print(f"  ! {name}: competition page failed: {err}", file=sys.stderr)
            continue

        cur = comp.get("current_round")
        all_rounds = comp.get("rounds") or []
        if cur is None or not all_rounds:
            continue
        targets = sorted(rd for rd in all_rounds if cur <= rd <= cur + 2)

        for rd in targets:
            jobstatus.report(f"{name}: refresh dates round {rd}")
            print(f"  > {name}: refresh dates round {rd}", file=sys.stderr)
            try:
                _dates_sweep_round(sb, comp, rd, session=session,
                                   github_run_id=github_run_id, delay=delay)
                refreshed += 1
            except Exception as err:  # noqa: BLE001 - keep sweeping other rounds/leagues
                failed += 1
                print(f"  ! {name}: dates refresh round {rd} failed: {err}",
                      file=sys.stderr)

    summary = f"Dates sweep done: {refreshed} round(s) refreshed, {failed} failed."
    print(summary, file=sys.stderr)
    jobstatus.done("success", message=summary)
    return {"refreshed": refreshed, "failed": failed}


def run_reporter_sweep(*, github_run_id: str | None, delay: float) -> dict:
    """Lightweight cron sweep: fetch reporter ratings for every FINAL match from
    the last REPORTER_SWEEP_MAX_AGE_DAYS days that still lacks them, across
    active reporter-covered competitions. Unlike run_scheduled this never
    crawls zerozero -- reporter_sync reads players from the DB and scrapes
    only the rating source (A Bola / Goal.com) -- so it's safe to run every 30
    min. It closes the gap the live watcher leaves: the watcher marks a match
    final but deliberately doesn't chain a reporter fetch, because the
    crónica isn't published until hours later -- and it keeps retrying a
    match every 30 min (see unscored_finished_matches) until the crónica
    shows up or the match ages out of the window."""
    sb = Supabase()
    comps = sb.active_competitions()
    print(f"Reporter sweep: {len(comps)} active competition(s).", file=sys.stderr)

    filled = covered = skipped = failed = 0
    for c in comps:
        comp_id = c.get("id")
        slug = c.get("slug")
        name = c.get("name") or slug or comp_id or "?"
        try:
            if not comp_id or not _reporter_covered(sb, comp_id, slug):
                skipped += 1
                print(f"  - {name}: skip (no reporter coverage)", file=sys.stderr)
                continue
            covered += 1
            n = _fetch_missing_reporters(sb, comp_id, github_run_id=github_run_id,
                                         delay=delay)
            if n:
                jobstatus.report(f"{name}: filled {n} reporter score(s)")
            else:
                print(f"  - {name}: no missing reporter scores", file=sys.stderr)
            filled += n
        except Exception as err:  # noqa: BLE001 - one league must not stop others
            failed += 1
            print(f"  ! {name}: reporter sweep failed: {err}", file=sys.stderr)

    summary = (f"Reporter sweep done: {filled} match(es) filled across "
               f"{covered} covered league(s), {skipped} skipped, {failed} failed.")
    print(summary, file=sys.stderr)
    jobstatus.done("success", message=summary)
    return {"filled": filled, "covered": covered,
            "skipped": skipped, "failed": failed}


def _zerozero_snapshot(sb: Supabase, match_id: str) -> dict[str, dict]:
    """zerozero's own per-player values for a match: read from stat_crawled when
    it holds them, so neither a ✎ fix nor an official value counts as a zerozero
    change."""
    rows = sb._rest("GET", (
        f"match_players?match_id=eq.{match_id}&select=player_id,"
        f"stat_crawled,{','.join(SETTLE_HISTORY_STATS)}")).json()
    snap = {}
    for r in rows:
        crawled = r.get("stat_crawled") or {}
        snap[r["player_id"]] = {
            k: int(v) if isinstance(v, bool) else v
            for k in SETTLE_HISTORY_STATS
            for v in [crawled[k] if k in crawled else r[k]]}
    return snap


def _record_zerozero_changes(sb: Supabase, match_id: str,
                             before: dict[str, dict], after: dict[str, dict]) -> int:
    """Store every value the re-crawl changed in zerozero_stat_history."""
    rows = []
    for pid in before.keys() | after.keys():
        b, a = before.get(pid) or {}, after.get(pid) or {}
        for stat in SETTLE_HISTORY_STATS:
            old, new = b.get(stat), a.get(stat)
            # Equal, or a player added to / dropped from the lineup with
            # nothing in this stat: not a change worth recording.
            if old == new or (old in (None, 0) and new in (None, 0)):
                continue
            rows.append({"match_id": match_id, "player_id": pid, "stat": stat,
                         "old_value": old, "new_value": new, "observed_at": _now()})
    sb.insert("zerozero_stat_history", rows)
    return len(rows)


def _settle_final_due(m: dict) -> bool:
    """True when zerozero hasn't been re-read for this match since
    SETTLE_FINAL_AFTER_HOURS after kickoff (the final settle re-crawl)."""
    ko = _parse_iso(m.get("kickoff_at"))
    scraped = _parse_iso(m.get("scraped_at"))
    if ko is None:
        return False
    return scraped is None or scraped < ko + timedelta(hours=SETTLE_FINAL_AFTER_HOURS)


def settle_due(sb: Supabase, comp_ids: list[str],
               now: datetime | None = None) -> list[tuple[tuple[str, ...], dict]]:
    """The settle sweep's work list, as (passes, match) pairs, most urgent
    first. A match is crawled once per run even when several passes want it;
    `passes` lists them all:
      'round end' -- an earlier match of a round whose last match is being
                     played (see ROUND_END_WINDOW_HOURS); it has a deadline.
      'first'     -- SETTLE_AFTER_HOURS after kickoff; stamps settled_crawl_at.
      'final'     -- SETTLE_FINAL_AFTER_HOURS after kickoff, once the first
                     pass is done; the crawl moves scraped_at past that point.
    At most SETTLE_MAX_PER_RUN matches."""
    if not comp_ids:
        return []
    now = now or datetime.now(timezone.utc)
    lo = (now - timedelta(days=SETTLE_MAX_AGE_DAYS)).isoformat()
    common = [("status", "eq.final"), ("url", "not.is.null"),
              ("competition_id", f"in.({','.join(comp_ids)})"),
              ("order", "kickoff_at")]
    first = sb._rest("GET", "matches", params=[
        ("select", "id,url,kickoff_at,scraped_at"), *common,
        ("settled_crawl_at", "is.null"),
        ("and", f"(kickoff_at.gte.{lo},kickoff_at.lte."
                f"{(now - timedelta(hours=SETTLE_AFTER_HOURS)).isoformat()})"),
        ("limit", str(SETTLE_MAX_PER_RUN)),
    ]).json()
    final = [m for m in sb._rest("GET", "matches", params=[
        ("select", "id,url,kickoff_at,scraped_at"), *common,
        ("settled_crawl_at", "not.is.null"),
        ("and", f"(kickoff_at.gte.{lo},kickoff_at.lte."
                f"{(now - timedelta(hours=SETTLE_FINAL_AFTER_HOURS)).isoformat()})"),
    ]).json() if _settle_final_due(m)]
    round_end = _round_end_recrawls(_rounds_ending(sb, comp_ids, now))

    passes: dict[str, list[str]] = {}
    matches: dict[str, dict] = {}  # insertion order = crawl order
    for kind, rows in (("round end", round_end), ("first", first), ("final", final)):
        for m in rows:
            passes.setdefault(m["id"], []).append(kind)
            matches.setdefault(m["id"], m)
    return [(tuple(passes[mid]), m) for mid, m in matches.items()][:SETTLE_MAX_PER_RUN]


def run_settle_sweep(*, github_run_id: str | None, delay: float) -> dict:
    """Hourly cron: re-crawl finished matches of active competitions so
    zerozero's post-match corrections land in the DB (and reach subscribers
    through the usual match_players webhooks): once SETTLE_AFTER_HOURS after
    kickoff (stamps matches.settled_crawl_at), once more
    SETTLE_FINAL_AFTER_HOURS after kickoff, and once while the match's round is
    about to close in Liga Lendária (see settle_due).
    Scheduled-trigger crawls never chain reporter fetches."""
    sb = Supabase()
    comp_ids = [c["id"] for c in sb.active_competitions() if c.get("id")]
    if not comp_ids:
        return {"settled": 0, "failed": 0}
    due = settle_due(sb, comp_ids)
    counts = {k: sum(1 for passes, _ in due if k in passes)
              for k in ("round end", "first", "final")}
    print(f"Settle sweep: {len(due)} finished match(es) to re-crawl "
          f"({counts['round end']} round end, {counts['first']} first, "
          f"{counts['final']} final).", file=sys.stderr)

    settled = failed = 0
    for i, (passes, m) in enumerate(due, 1):
        jobstatus.report(f"Settle re-crawl {m['id']} ({', '.join(passes)})",
                         current=i, total=len(due))
        try:
            before = _zerozero_snapshot(sb, m["id"])
            run(jornada=None, match_url=m["url"], run_id=None, trigger="schedule",
                github_run_id=github_run_id, delay=delay)
            if "first" in passes:
                sb.update("matches", f"id=eq.{m['id']}",
                          {"settled_crawl_at": _now()})
            settled += 1
            try:  # history is a side record: never fail the re-crawl over it
                n = _record_zerozero_changes(sb, m["id"], before,
                                             _zerozero_snapshot(sb, m["id"]))
                if n:
                    print(f"  {m['id']}: {n} zerozero value(s) changed since the "
                          "first crawl", file=sys.stderr)
            except Exception as err:  # noqa: BLE001
                print(f"  ! {m['id']}: could not record zerozero changes: {err}",
                      file=sys.stderr)
        except Exception as err:  # noqa: BLE001 - retried next hour, within the window
            failed += 1
            print(f"  ! settle re-crawl {m['id']} failed: {err}", file=sys.stderr)

    summary = f"Settle sweep done: {settled} re-crawled, {failed} failed."
    print(summary, file=sys.stderr)
    jobstatus.done("success", message=summary)
    return {"settled": settled, "failed": failed}


def _env(*names: str) -> str | None:
    """First non-empty environment variable among names."""
    for n in names:
        v = os.environ.get(n)
        if v and v.strip():
            return v.strip()
    return None


def _flag(v: str | None) -> bool:
    """Truthy parse for env-var flags ('1'/'true'/'yes'/'on')."""
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _competition_url(arg: str | None, sb: "Supabase | None" = None) -> str | None:
    """Resolve a competition CLI/env value to a landing-page URL. Accepts a
    full URL, a bare zerozero slug (e.g. 'liga-portuguesa'), or a numeric
    id_edicao (e.g. '176026') which is resolved via the DB to a slug."""
    if not arg:
        return None
    if arg.startswith("http"):
        return arg
    if arg.isdigit() and sb is not None:
        # Numeric id_edicao — look up the slug from the competitions table.
        rows = sb._rest("GET", f"competitions?id=eq.{arg}&select=slug").json()
        slug = (rows[0].get("slug") if rows else None) or arg
        return f"{crawler.BASE}/competicao/{slug}"
    return f"{crawler.BASE}/competicao/{arg}"


def main() -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--jornada", type=int,
                      help="Round to crawl & sync (defaults to current round).")
    mode.add_argument("--match", help="Single match URL to crawl & sync.")
    ap.add_argument("--competition",
                    help="Competition to crawl: a zerozero slug (e.g. "
                         "'liga-portuguesa') or a full landing-page URL. "
                         "Defaults to Liga Portugal.")
    ap.add_argument("--backfill", action="store_true",
                    help="Crawl every round of --competition that isn't already "
                         "complete (missing or with non-final games).")
    ap.add_argument("--force", action="store_true",
                    help="With --backfill, re-crawl every round even if final.")
    ap.add_argument("--scheduled", action="store_true",
                    help="Multi-league cron sweep: crawl only the rounds that "
                         "need an update across every active competition. This is "
                         "what the 6-hourly schedule runs.")
    ap.add_argument("--reporter-sweep", action="store_true",
                    help="Lightweight cron sweep: only fetch reporter ratings for "
                         "FINAL matches that still lack them (never crawls "
                         "zerozero). This is what the 30-minute schedule runs.")
    ap.add_argument("--dates-only", action="store_true",
                    help="With --jornada/--competition, refresh only "
                         "played_on/kickoff_at for that round (one request, no "
                         "match-page visits, no score/status/lineup changes) "
                         "instead of a full round crawl.")
    ap.add_argument("--dates-sweep", action="store_true",
                    help="Lightweight cron sweep: refresh fixture dates only "
                         "(current round + next 2) across every active "
                         "competition (never visits a match page). This is "
                         "what the daily schedule runs.")
    ap.add_argument("--settle-sweep", action="store_true",
                    help="Hourly cron: re-crawl each finished match once, "
                         f"{SETTLE_AFTER_HOURS} h after kickoff, to pick up "
                         "zerozero's post-match corrections.")
    ap.add_argument("--run-id", type=int,
                    help="Existing crawl_runs row to update (else a new one is created).")
    ap.add_argument("--trigger", default="manual", choices=["manual", "schedule"],
                    help="How this run was triggered (for the log).")
    ap.add_argument("--github-run-id", default=os.environ.get("GITHUB_RUN_ID"),
                    help="GitHub Actions run id, stored for linking.")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="Polite delay between zerozero requests.")
    args = ap.parse_args()

    # CLI flags win; otherwise fall back to env vars (set by the workflow, so
    # the workflow step needs no shell-specific conditionals).
    jornada = args.jornada
    match_url = args.match
    if jornada is None and match_url is None:
        match_url = _env("IN_MATCH")
        if not match_url:
            jor = _env("IN_JORNADA")
            jornada = int(jor) if jor else None

    run_id = args.run_id
    if run_id is None:
        rid = _env("IN_RUN_ID")
        run_id = int(rid) if rid else None

    trigger = args.trigger
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        trigger = "schedule"

    competition_url = _competition_url(
        args.competition or _env("IN_COMPETITION"), Supabase())
    backfill = args.backfill or _flag(_env("IN_BACKFILL"))
    force = args.force or _flag(_env("IN_FORCE"))

    # The cron fires with no inputs: sweep every active league and crawl only the
    # rounds that need it, instead of always re-crawling one league's current
    # round. A dispatch that *does* carry inputs (jornada/match/competition/
    # backfill) still takes the targeted path below.
    no_targets = (jornada is None and match_url is None
                  and competition_url is None and not backfill)

    # The 30-minute reporter sweep (its own workflow) sets IN_REPORTER_SWEEP, so
    # it must be checked before the generic schedule->run_scheduled fallback.
    if args.reporter_sweep or _flag(_env("IN_REPORTER_SWEEP")):
        run_reporter_sweep(github_run_id=args.github_run_id, delay=args.delay)
        return 0

    # Same reasoning: the daily dates sweep is its own no-args cron job and
    # must be checked before the generic schedule->run_scheduled fallback.
    if args.dates_sweep or _flag(_env("IN_DATES_SWEEP")):
        run_dates_sweep(github_run_id=args.github_run_id, delay=args.delay)
        return 0

    if args.settle_sweep or _flag(_env("IN_SETTLE_SWEEP")):
        run_settle_sweep(github_run_id=args.github_run_id, delay=args.delay)
        return 0

    if (args.scheduled or _flag(_env("IN_SCHEDULED"))
            or (trigger == "schedule" and no_targets)):
        run_scheduled(github_run_id=args.github_run_id, delay=args.delay)
        return 0

    if backfill:
        run_backfill(competition_url=competition_url or crawler.COMPETITION_URL,
                     run_id=run_id, trigger=trigger,
                     github_run_id=args.github_run_id, delay=args.delay,
                     force=force)
        return 0

    if (args.dates_only or _flag(_env("IN_DATES_ONLY"))) and not match_url:
        run_dates(jornada=jornada, run_id=run_id, trigger=trigger,
                 github_run_id=args.github_run_id, delay=args.delay,
                 competition_url=competition_url)
        return 0

    run(jornada=jornada, match_url=match_url, run_id=run_id,
        trigger=trigger, github_run_id=args.github_run_id, delay=args.delay,
        competition_url=competition_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
