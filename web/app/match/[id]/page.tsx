import Link from "next/link";
import { createClient } from "@/lib/supabase/server";
import CrawlButton from "@/components/CrawlButton";
import Lineup from "@/components/Lineup";
import LiveRefresh from "@/components/LiveRefresh";
import StatusBadge from "@/components/StatusBadge";
import ReporterLinker from "@/components/ReporterLinker";

export const dynamic = "force-dynamic";

export default async function MatchPage({
  params,
}: {
  params: { id: string };
}) {
  const supabase = createClient();

  const { data: match } = await supabase
    .from("matches")
    .select(
      "id, round, played_on, home_score, away_score, url, status, minute, " +
        "home_team_id, away_team_id, competition_id, lp_round, lp_fixture, " +
        "home_team:teams!matches_home_team_id_fkey(id,name), " +
        "away_team:teams!matches_away_team_id_fkey(id,name)",
    )
    .eq("id", params.id)
    .maybeSingle();

  const [{ data: players }, { data: matchEvents }] = await Promise.all([
    supabase.from("match_player_details").select("*").eq("match_id", params.id),
    supabase
      .from("match_events")
      .select("player_id, event_type, minute, extra_time")
      .eq("match_id", params.id),
  ]);

  const { data: reporter } = await supabase
    .from("matches_reporter_link")
    .select("*")
    .eq("match_id", params.id)
    .maybeSingle();

  const m = match as any;
  const rep = reporter as any;

  // Official ligaportugal.pt match page (same URL the /official-diff report
  // links to). Only for matches the official job has mapped (lp_round set).
  // Shown in the phone-only sources line; errors just drop the link.
  let officialUrl: string | null = null;
  if (m?.competition_id && m?.lp_round != null && m?.lp_fixture != null) {
    const { data: lpComp } = await supabase
      .from("competitions")
      .select("lp_season, lp_competition")
      .eq("id", m.competition_id)
      .maybeSingle();
    const c = lpComp as any;
    if (c?.lp_season && c?.lp_competition) {
      officialUrl =
        `https://www.ligaportugal.pt/match/${c.lp_season}/${c.lp_competition}/` +
        `${m.lp_round}/${m.lp_fixture}?tab=match_formations`;
    }
  }

  // Group match_events by player_id and attach to each player row.
  const evByPlayer = new Map<string, any[]>();
  for (const ev of (matchEvents ?? []) as any[]) {
    const arr = evByPlayer.get(ev.player_id) ?? [];
    arr.push(ev);
    evByPlayer.set(ev.player_id, arr);
  }
  const ps = ((players ?? []) as any[]).map((p) => ({
    ...p,
    events: (evByPlayer.get(p.player_id) ?? []).sort(
      (a: any, b: any) => a.minute - b.minute || (a.extra_time ?? 0) - (b.extra_time ?? 0),
    ),
  }));

  // Which reporter source produced this match's ratings (Goal carries a
  // goal_match_url; everything else is A Bola). Drives labels + raw display.
  const isGoal = !!rep?.goal_match_url;
  const sourceLabel = isGoal ? "Goal" : "A Bola";

  const coverage = (teamId: string) => {
    const t = ps.filter((p) => p.team_id === teamId && !p.did_not_play);
    return { linked: t.filter((p) => p.reporter_linked).length, total: t.length };
  };
  const homeCov = coverage(m?.home_team_id);
  const awayCov = coverage(m?.away_team_id);

  // Ratings were fetched (rep exists, at least one side non-empty) but none
  // of them carry the MVP flag. Often correct -- the source article just
  // never named a standout -- but worth surfacing so it can be checked
  // against the printed edition and set by hand (★ MVP button below).
  const repRatings = [...(rep?.home_ratings || []), ...(rep?.away_ratings || [])];
  const mvpMissing = !!rep && repRatings.length > 0 && !repRatings.some((r: any) => r.is_mvp);
  // Unlike mvpMissing, this is never a genuine editorial gap -- A Bola always
  // gives its MVP a number -- so it always means the scraper failed to pull
  // the score off whatever MVP-card layout this article used (e.g. Fotis
  // Ioannidis / Sporting-V. Guimarães 2026-08-14, where the score led the
  // narrative paragraph instead of sitting in the labelled line).
  const mvpScoreMissing = repRatings.some(
    (r: any) => r.is_mvp && (r.score === null || r.score === undefined),
  );

  if (!m) {
    return (
      <div className="panel">
        <p>Match not found. It may not have been crawled yet.</p>
        <Link href="/">← Dashboard</Link>
      </div>
    );
  }

  const reporterUrls: string[] = rep?.urls || [];

  return (
    <div className="matchpage">
      <LiveRefresh active={m.status === "live"} />
      <div className="panel mp-head">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <div>
            <div className="row muted" style={{ gap: 8 }}>
              {m.round ? <span>Round {m.round} ·</span> : null}
              <span>{m.played_on ?? ""}</span>
              <StatusBadge status={m.status} minute={m.minute} />
            </div>
            <h2 style={{ margin: "6px 0" }}>
              {m.home_team?.name}{" "}
              <span className="score">
                {m.status === "scheduled"
                  ? "vs"
                  : `${m.home_score ?? "–"}-${m.away_score ?? "–"}`}
              </span>{" "}
              {m.away_team?.name}
            </h2>
          </div>
          <span className="row">
            {m.status !== "final" && (
              <CrawlButton kind="watch" target={m.url} label="Watch live" />
            )}
            <CrawlButton kind="match" target={m.url} label="Re-crawl match" />
            <CrawlButton kind="reporter" target={m.id} label="Fetch reporter score" />
          </span>
        </div>
        {/* Phone only: the pages to check against, up top instead of at the
            bottom of a long scroll (desktop keeps the source line below). */}
        <div className="phone-only srclinks">
          {reporterUrls.map((u, i) => (
            <a key={u} href={u} target="_blank" rel="noreferrer">
              {isGoal ? "Goal" : reporterUrls.length > 1 ? `A Bola ${i + 1}` : "A Bola"} ↗
            </a>
          ))}
          {m.url && (
            <a href={m.url} target="_blank" rel="noreferrer">
              zerozero ↗
            </a>
          )}
          {officialUrl && (
            <a href={officialUrl} target="_blank" rel="noreferrer">
              official ↗
            </a>
          )}
        </div>
      </div>

      <div className="panel mp-lineup">
        <Lineup
          home={{ id: m.home_team_id, name: m.home_team?.name }}
          away={{ id: m.away_team_id, name: m.away_team?.name }}
          players={ps}
          reporterFetched={!!rep}
          matchId={m.id}
        />
      </div>

      {rep && (
        <div className="panel mp-link">
          <div className="row" style={{ justifyContent: "space-between" }}>
            <h2 style={{ margin: 0 }}>Reporter linking — {sourceLabel}</h2>
            <span className="row" style={{ gap: 6 }}>
              <CovChip label={m.home_team?.name} c={homeCov} />
              <CovChip label={m.away_team?.name} c={awayCov} />
            </span>
          </div>
          <p className="muted" style={{ fontSize: 13, margin: "4px 0 12px" }}>
            Every player who appeared should be linked. Fix nicknames / parsing
            gaps below — name links are remembered for future games.
          </p>
          {mvpMissing && (
            <p
              className="muted"
              style={{ fontSize: 13, margin: "0 0 12px", color: "var(--red)" }}
            >
              ⚠ No MVP found in the source article — either it genuinely named
              none, or it's a parsing gap. Check the printed edition and set it
              with the ★ MVP button below.
            </p>
          )}
          {mvpScoreMissing && (
            <p
              className="muted"
              style={{ fontSize: 13, margin: "0 0 12px", color: "var(--red)" }}
            >
              ⚠ The MVP has no score — the source article rated them, but the
              scraper didn't find it (a parsing gap, not an editorial one).
              Check the crawl.
            </p>
          )}
          <ReporterLinker
            matchId={m.id}
            home={{ id: m.home_team_id, name: m.home_team?.name }}
            away={{ id: m.away_team_id, name: m.away_team?.name }}
            players={ps}
            homeRatings={rep.home_ratings || []}
            awayRatings={rep.away_ratings || []}
          />
        </div>
      )}

      <div className="panel mp-scraped">
        <h2>Reporter ratings — {sourceLabel} (as scraped)</h2>
        {rep ? (
          <>
            <ReporterTable title={m.home_team?.name} rows={rep.home_ratings || []} showRaw={isGoal} />
            <ReporterTable title={m.away_team?.name} rows={rep.away_ratings || []} showRaw={isGoal} />
            <p className="muted" style={{ fontSize: 13, marginTop: 10 }}>
              Source{(rep.urls || []).length > 1 ? "s" : ""}:{" "}
              {(rep.urls || []).map((u: string, i: number) => (
                <span key={u}>
                  {i > 0 ? " · " : ""}
                  <a href={u} target="_blank" rel="noreferrer">
                    {isGoal ? "Goal match page" : `A Bola article ${i + 1}`}
                  </a>
                </span>
              ))}
              {rep.fetched_at && (
                <span> · fetched {new Date(rep.fetched_at).toLocaleString()}</span>
              )}
            </p>
          </>
        ) : (
          <p className="muted">
            No reporter ratings yet — press “Fetch reporter score”.
          </p>
        )}
      </div>

      <p className="mp-back">
        {m.round ? (
          <Link href={`/round/${m.round}`}>← Round {m.round}</Link>
        ) : (
          <Link href="/">← Dashboard</Link>
        )}
      </p>
    </div>
  );
}

function CovChip({ label, c }: { label?: string; c: { linked: number; total: number } }) {
  if (!c.total) return null;
  const ok = c.linked === c.total;
  return (
    <span className={`cov ${ok ? "ok" : "warn"}`} title={`${label ?? ""} linking`}>
      {ok ? "✓" : "⚠"} {c.linked}/{c.total}
    </span>
  );
}

function ReporterTable({ title, rows, showRaw }: { title: string; rows: any[]; showRaw?: boolean }) {
  if (!rows?.length) return null;
  return (
    <div style={{ marginBottom: 14 }}>
      <h3 style={{ margin: "0 0 6px" }}>{title}</h3>
      <div className="tablewrap">
      <table>
        <thead>
          <tr>
            <th>Player</th>
            {showRaw && <th className="num">Raw</th>}
            <th className="num">Score</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={r.player_id || r.player_name || i}>
              <td>{r.player_name}</td>
              {showRaw && (
                <td className="num">{r.raw_score != null ? Number(r.raw_score).toFixed(2) : "–"}</td>
              )}
              <td className="num score">{r.score ?? "–"}</td>
              <td>{r.is_mvp ? <span className="live-badge">MVP</span> : ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
      </div>
    </div>
  );
}
