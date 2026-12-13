import clsx from "clsx";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { ChevronLeftIcon, ChevronRightIcon, ClockIcon, PlusIcon, SearchIcon } from "../components/agent/icons";
import { SEVERITIES, SEVERITY_LABEL, SEVERITY_STYLE, STATUS_META, MODE_META, isActive } from "../components/scan";
import { Badge, Button, Card, ErrorNote, PageHeader, Spinner, relativeTime } from "../components/ui";
import { cancelScan, deleteScan, errorMessage, listScans, type Scan, type ScanList, type Severity } from "../lib/api";
import { useAuth } from "../lib/auth";
import { continueKind } from "../lib/continueScan";
import { formatCost, formatDuration, scanDuration, targetsLabel } from "../lib/format";
import { pageRange, scansSummary, SEVERITY_LETTER, TILES, type Counts, type ScanFilter } from "../lib/scansList";
import { confirm } from "../lib/confirm";

const PAGE = 15;
const LIVE_LIMIT = 100;
const HISTORY_FILTERS = TILES.filter(({ value }) => value !== "running" && value !== "queued");


function useDebounced<T>(value: T, ms: number): T {
  const [late, setLate] = useState(value);
  useEffect(() => {
    const id = setTimeout(() => setLate(value), ms);
    return () => clearTimeout(id);
  }, [value, ms]);
  return late;
}

function Targets({ scan, className }: { scan: Scan; className?: string }) {
  const { first, more } = targetsLabel(scan.targets);
  return (
    <span className={clsx("flex min-w-0 items-center gap-2", className)}>
      <span className="truncate">{first}</span>
      {more > 0 && <span className="shrink-0 rounded-md bg-white/10 px-1.5 py-0.5 text-[11px] font-normal text-slate-300">+{more}</span>}
    </span>
  );
}

/** Findings by level as lettered chips: "C 1  H 2  M 4". The letter carries the level, not only the colour. */
function SeverityChips({ counts, empty }: { counts: Partial<Record<Severity, number>>; empty: string }) {
  const present = SEVERITIES.filter((s) => counts[s]);
  if (present.length === 0) return <span className="text-[13px] text-slate-400">{empty}</span>;
  return (
    <span className="flex flex-wrap gap-1">
      {present.map((s) => (
        <span key={s} title={SEVERITY_LABEL[s]} className={clsx("rounded-md border px-1.5 py-0.5 font-mono text-[11px] font-semibold", SEVERITY_STYLE[s].chip)}>
          {SEVERITY_LETTER[s] ?? "?"} {counts[s]}
        </span>
      ))}
    </span>
  );
}

function Meta({ scan, showOwner }: { scan: Scan; showOwner: boolean }) {
  return (
    <>
      {MODE_META[scan.scan_mode].label} · {scan.runner_name ?? "раннер удалён"}
      {scan.parent_scan_id !== null && ` · из #${scan.parent_scan_id}`}
      {scan.resume_count > 0 && ` · продолжен ×${scan.resume_count}`}
      {showOwner && ` · ${scan.owner_email}`}
    </>
  );
}

const ScheduleChip = ({ scan }: { scan: Scan }) =>
  scan.schedule_id === null ? null : (
    <span className="inline-flex max-w-[12rem] items-center gap-1 rounded-md border border-white/[0.12] px-1.5 text-slate-300">
      <ClockIcon className="h-3 w-3 shrink-0" />
      <span className="truncate">{scan.schedule_name ?? `расписание #${scan.schedule_id}`}</span>
    </span>
  );

/** A scan that is running (or being stopped): how long, what it has found and spent so far. */
function LiveCard({ scan, showOwner, canStop, onStop }: { scan: Scan; showOwner: boolean; canStop: boolean; onStop: () => void }) {
  const stopping = scan.status === "cancelling";
  const elapsed = scanDuration(scan, Date.now());
  const budget = scan.max_budget;
  const spent = scan.cost ?? 0;
  const share = budget ? Math.min(100, Math.round((spent / budget) * 100)) : null;
  return (
    <article className="glass flex min-w-0 flex-col gap-3 overflow-hidden p-4 [border-left:3px_solid_var(--action)]">
      <div className="flex items-center justify-between gap-3 text-xs">
        <span className={clsx("inline-flex items-center gap-2 font-medium", stopping ? "text-signal-warn" : "text-accent-soft")}>
          <span className={clsx("h-2 w-2 rounded-full", stopping ? "bg-signal-warn" : "bg-[var(--action)]")} />
          {STATUS_META[scan.status].label}
          {elapsed !== null && ` · ${formatDuration(elapsed)}`}
        </span>
        <span className="font-mono text-slate-400">#{scan.id}</span>
      </div>
      <div className="min-w-0">
        <h3 className="text-[17px] font-semibold text-white">
          <Targets scan={scan} />
        </h3>
        <p className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-slate-400">
          <Meta scan={scan} showOwner={showOwner} />
          <ScheduleChip scan={scan} />
        </p>
      </div>
      <div className="flex flex-wrap gap-x-7 gap-y-3">
        <div className="flex flex-col gap-1.5">
          <span className="text-[11px] text-slate-400">Находки на этот момент</span>
          <SeverityChips counts={scan.severity_counts} empty="пока нет" />
        </div>
        <div className="flex min-w-0 flex-1 basis-44 flex-col gap-1.5">
          <span className="text-[11px] text-slate-400">
            Стоимость · {budget ? `${formatCost(spent)} из ${formatCost(budget)}` : "без лимита"}
          </span>
          {share !== null ? (
            <span className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-white/10" title={`${share}% лимита`}>
              <span className={clsx("block h-full rounded-full", share >= 90 ? "bg-signal-bad" : share >= 70 ? "bg-signal-warn" : "bg-[var(--action)]", "transition-[width] duration-700")} style={{ width: `${share}%` }} />
            </span>
          ) : (
            <span className="font-mono text-[13px] font-medium text-white">{formatCost(scan.cost)}</span>
          )}
        </div>
      </div>
      <div className="flex flex-wrap gap-2">
        <Link to={`/scans/${scan.id}`} className="inline-flex h-10 items-center rounded-xl border border-white/[0.12] bg-white/5 px-4 text-[13px] font-medium text-white transition-colors hover:bg-white/10">
          Открыть ход скана
        </Link>
        {canStop && !stopping && (
          <Button variant="danger" className="h-10 text-[13px]" onClick={onStop}>
            Остановить
          </Button>
        )}
      </div>
    </article>
  );
}

function QueuedRow({ scan, showOwner, canStop, onStop }: { scan: Scan; showOwner: boolean; canStop: boolean; onStop: () => void }) {
  return (
    <li className="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 text-sm">
      <ClockIcon className="h-4 w-4 shrink-0 text-slate-400" />
      <div className="min-w-0 flex-1 basis-52">
        <Link to={`/scans/${scan.id}`} className="block font-medium text-white hover:underline">
          <Targets scan={scan} />
        </Link>
        <div className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-slate-400">
          <span className="font-mono">#{scan.id}</span> · <Meta scan={scan} showOwner={showOwner} />
          <ScheduleChip scan={scan} />
        </div>
      </div>
      <span className="text-xs text-slate-400">{relativeTime(scan.created_at)}</span>
      {canStop && <Button onClick={onStop}>Отменить</Button>}
    </li>
  );
}

function SectionTitle({ title, count }: { title: string; count: number | null }) {
  return (
    <div className="flex items-center gap-2">
      <h2 className="text-base font-semibold">{title}</h2>
      {count !== null && <Badge>{count}</Badge>}
    </div>
  );
}

function HistoryRow({ scan, showOwner, canContinue, selection }: {
  scan: Scan;
  showOwner: boolean;
  canContinue: boolean;
  selection: { checked: boolean; disabled: boolean; toggle: () => void } | null;
}) {
  const duration = scanDuration(scan, Date.now());
  const status = STATUS_META[scan.status];
  const tone = scan.status === "succeeded" ? "ok" : scan.status === "failed" ? "bad" : scan.status === "vulns_found" ? "warn" : "muted";
  return (
    <tr className={selection?.checked ? "bg-[var(--tint)]" : "hover:bg-accent/[0.05]"}>
      <td className="px-3 py-3">
        {selection && (
          <input type="checkbox" className="h-4 w-4 accent-[var(--action)]"
            aria-label={`Выбрать скан #${scan.id}`} checked={selection.checked} disabled={selection.disabled}
            onChange={selection.toggle} />
        )}
      </td>
      <td className="max-w-[25rem] py-3 pr-4">
        <Link to={`/scans/${scan.id}`} className="block text-sm font-medium text-white hover:underline">
          <Targets scan={scan} />
        </Link>
        <div className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-slate-400">
          <span className="font-mono">#{scan.id}</span> · <Meta scan={scan} showOwner={showOwner} />
          <ScheduleChip scan={scan} />
        </div>
        {scan.status === "failed" && scan.status_detail && <div className="line-clamp-1 text-xs text-signal-bad">{scan.status_detail}</div>}
      </td>
      <td className="px-3 py-3"><Badge tone={tone}>{status.label}</Badge></td>
      <td className="px-3 py-3"><SeverityChips counts={scan.severity_counts} empty="—" /></td>
      <td className="whitespace-nowrap px-3 py-3 text-xs text-slate-300">{duration === null ? "—" : formatDuration(duration)}</td>
      <td className="whitespace-nowrap px-3 py-3 font-mono text-xs text-slate-300">{formatCost(scan.cost)}</td>
      <td className="whitespace-nowrap px-3 py-3 text-xs text-slate-400">{relativeTime(scan.finished_at ?? scan.started_at ?? scan.created_at)}</td>
      <td className="px-3 py-3">
        {canContinue && (
          <Link to={`/scans/${scan.id}`} state={{ continue: true }} className="text-xs font-medium text-accent-soft hover:underline">
            Продолжить
          </Link>
        )}
      </td>
    </tr>
  );
}

export default function Scans() {
  const { hasRole, user } = useAuth();
  const [params, setParams] = useSearchParams();
  const rawSchedule = params.get("schedule");
  const scheduleId = rawSchedule !== null && /^\d+$/.test(rawSchedule) ? Number(rawSchedule) : null;
  const [filter, setFilter] = useState<ScanFilter>("all");
  const [page, setPage] = useState(0);
  const [criticalOnly, setCriticalOnly] = useState(false);
  const [sort, setSort] = useState<"recent" | "critical">("recent");
  const [selected, setSelected] = useState<Set<number>>(() => new Set());
  const [deleting, setDeleting] = useState(false);
  const [deleteNote, setDeleteNote] = useState<{ summary: string; failures: string[] } | null>(null);
  const [search, setSearch] = useState("");
  // An administrator sees everybody's scans: their own and the others' are two tabs, so one's own work is not buried.
  const splitByOwner = hasRole("admin");
  const [owner, setOwner] = useState<"mine" | "others">("mine");
  const query = useDebounced(search.trim(), 300);
  const [live, setLive] = useState<Scan[] | null>(null);
  const [history, setHistory] = useState<ScanList | null>(null);
  const [counts, setCounts] = useState<Counts | null>(null);
  const [error, setError] = useState<string | null>(null);
  const requestId = useRef(0);


  const load = useCallback(async () => {
    const mine = ++requestId.current;
    const common = { schedule_id: scheduleId ?? undefined, q: query || undefined, owner: splitByOwner ? owner : undefined };
    const status = filter === "all" ? undefined : filter;
    try {
      const [liveList, historyList] = await Promise.all([
        listScans({ ...common, active: true, limit: LIVE_LIMIT }),
        listScans({ ...common, status, active: false, critical_only: criticalOnly || undefined, sort, limit: PAGE, offset: page * PAGE }),
      ]);
      if (mine !== requestId.current) return;
      setLive(liveList.items);
      setHistory(historyList);
      setCounts(liveList.counts);
      const lastPage = Math.max(0, Math.ceil(historyList.total / PAGE) - 1);
      if (page > lastPage) setPage(lastPage);
      setError(null);
    } catch (e) {
      if (mine === requestId.current) setError(errorMessage(e));
    }
  }, [filter, page, scheduleId, query, splitByOwner, owner, criticalOnly, sort]);

  useEffect(() => {
    setLive(null);
    setHistory(null);
    setSelected(new Set());
    void load();
  }, [load]);

  // Keep the page fresh while anything on it is still moving.
  const anyActive = (live?.some((s) => isActive(s.status)) ?? false) || (counts ? (counts.running ?? 0) + (counts.queued ?? 0) + (counts.cancelling ?? 0) > 0 : false);
  useEffect(() => {
    if (!anyActive) return;
    const id = setInterval(() => !document.hidden && void load(), 3000);
    return () => clearInterval(id);
  }, [anyActive, load]);

  const canCreate = hasRole("admin", "operator");
  const showOwner = splitByOwner ? owner === "others" : !hasRole("operator");
  const canModify = (scan: Scan) => hasRole("admin") || (hasRole("operator") && scan.user_id === user?.id);
  const stop = async (scan: Scan) => {
    if (!await confirm(scan.status === "queued" ? `Отменить скан #${scan.id}?` : `Остановить скан #${scan.id}? Уже найденное сохранится.`)) return;
    try {
      await cancelScan(scan.id);
      await load();
    } catch (e) {
      setError(errorMessage(e));
    }
  };
  const loading = live === null && history === null && !error;
  const running = live?.filter((s) => s.status !== "queued") ?? [];
  const queued = live?.filter((s) => s.status === "queued") ?? [];
  const rows = history?.items ?? [];
  const pages = history ? Math.max(1, Math.ceil(history.total / PAGE)) : 1;
  const selectable = rows.filter(canModify).map((scan) => scan.id);
  const chosen = selectable.filter((id) => selected.has(id));
  const allSelected = selectable.length > 0 && chosen.length === selectable.length;
  const toggle = (id: number) => setSelected((current) => {
    const next = new Set(current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });

  const removeSelected = async () => {
    if (chosen.length === 0 || !await confirm(`Удалить выбранные сканы (${chosen.length}) вместе с отчётами и журналами? Это действие необратимо.`)) return;
    setDeleting(true);
    setDeleteNote(null);
    const failed = new Set<number>();
    const failures: string[] = [];
    // Reuse the same authorization, active-state and continuation checks as single deletion.
    for (const id of chosen) {
      try {
        await deleteScan(id);
      } catch (e) {
        failed.add(id);
        failures.push(`#${id} — ${errorMessage(e)}`);
      }
    }
    setSelected(failed);
    setDeleteNote({ summary: `Удалено: ${chosen.length - failed.size} из ${chosen.length}`, failures });
    setDeleting(false);
    await load();
  };

  return (
    <div className="scans-page">
      <PageHeader title="Сканы" subtitle={counts ? scansSummary(counts) : undefined}
        action={canCreate && <Link to="/scans/new"><Button variant="primary"><PlusIcon /> Новый скан</Button></Link>} />

      <div className="mb-5 flex flex-wrap items-center gap-3">
        <label className="flex h-10 w-80 max-w-full items-center gap-2 rounded-lg border border-white/10 bg-ink-900 px-3 text-slate-400">
          <SearchIcon />
          <input type="search" value={search} disabled={deleting} aria-label="Найти скан по цели или номеру"
            placeholder="Найти по цели или номеру" className="min-w-0 flex-1 bg-transparent text-sm outline-none"
            onChange={(e) => { setSearch(e.target.value); setPage(0); setSelected(new Set()); }} />
        </label>
        {splitByOwner && (
          <label className="flex items-center gap-2 text-sm text-slate-400">
            Владелец
            <select className="field !w-auto" value={owner} disabled={deleting}
              onChange={(e) => { setOwner(e.target.value as typeof owner); setPage(0); }}>
              <option value="mine">Мои сканы</option>
              <option value="others">Сканы других</option>
            </select>
          </label>
        )}
        {scheduleId !== null && (
          <button type="button" disabled={deleting} data-testid="schedule-filter" className="text-sm text-accent-soft hover:underline"
            onClick={() => { setParams({}); setPage(0); }}>
            Расписание #{scheduleId} · сбросить
          </button>
        )}
      </div>

      <ErrorNote message={error} />
      {loading && <div className="flex justify-center py-16"><Spinner className="h-6 w-6" /></div>}

      {!loading && (
        <div className="grid gap-6">
          <section aria-label="Выполняются" className="space-y-2.5">
            <SectionTitle title="Выполняются" count={counts ? (counts.running ?? 0) + (counts.cancelling ?? 0) : null} />
            {running.length > 0 ? (
              <div className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(100%,22rem),1fr))]">
                {running.map((scan) => <LiveCard key={scan.id} scan={scan} showOwner={showOwner} canStop={canModify(scan)}
                  onStop={() => void stop(scan)} />)}
              </div>
            ) : <p className="text-sm text-slate-400">Нет выполняющихся сканов.</p>}
          </section>

          <section aria-label="В очереди" className="space-y-2.5">
            <SectionTitle title="В очереди" count={counts?.queued ?? 0} />
            {queued.length > 0 ? (
              <Card className="overflow-hidden">
                <ul className="divide-y divide-white/10">
                  {queued.map((scan) => <QueuedRow key={scan.id} scan={scan} showOwner={showOwner} canStop={canModify(scan)}
                    onStop={() => void stop(scan)} />)}
                </ul>
              </Card>
            ) : <p className="text-sm text-slate-400">Очередь пуста.</p>}
          </section>

          <section aria-label="Завершённые" className="space-y-2.5">
            <SectionTitle title="Завершённые" count={history?.total ?? null} />
            <Card className="overflow-hidden">
              <div className="flex flex-wrap items-center gap-3 border-b border-white/10 px-4 py-3 text-sm">
                <label className="flex items-center gap-2 text-slate-400">
                  Статус
                  <select className="field !w-auto" value={filter} disabled={deleting}
                    onChange={(e) => { setFilter(e.target.value as ScanFilter); setPage(0); }}>
                    {HISTORY_FILTERS.map(({ value, label }) => <option key={value} value={value}>{label}</option>)}
                  </select>
                </label>
                <label className="flex items-center gap-2 text-slate-400">
                  Сортировка
                  <select className="field !w-auto" value={sort} disabled={deleting}
                    onChange={(e) => { setSort(e.target.value as typeof sort); setPage(0); }}>
                    <option value="recent">Сначала новые</option>
                    <option value="critical">По числу критических</option>
                  </select>
                </label>
                <label className="flex items-center gap-2 font-medium">
                  <input type="checkbox" className="h-4 w-4 accent-[var(--action)]" checked={criticalOnly} disabled={deleting}
                    onChange={(e) => { setCriticalOnly(e.target.checked); setPage(0); }} />
                  Только с критическими
                </label>
                {chosen.length > 0 && (
                  <div className="ml-auto flex flex-wrap items-center gap-2">
                    <span className="text-xs text-slate-400">Выбрано: {chosen.length}</span>
                    <Button disabled={deleting} onClick={() => setSelected(new Set())}>Снять выбор</Button>
                    <Button variant="danger" loading={deleting} onClick={() => void removeSelected()}>Удалить выбранные</Button>
                  </div>
                )}
              </div>
              {deleteNote && (
                <div className="border-b border-white/10 px-4 py-3 text-sm" role="status">
                  <p>{deleteNote.summary}</p>
                  {deleteNote.failures.length > 0 && <ul className="mt-1 space-y-1 text-xs text-signal-bad">
                    {deleteNote.failures.map((failure) => <li key={failure}>{failure}</li>)}
                  </ul>}
                </div>
              )}
              {rows.length === 0 ? (
                <p className="px-4 py-6 text-sm text-slate-400">
                  {criticalOnly ? "Завершённых сканов с критическими находками нет." : "Завершённых сканов по этим условиям нет."}
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full min-w-[49rem] border-collapse text-left">
                    <thead className="border-b border-white/10 bg-[var(--wash)] text-xs text-slate-400">
                      <tr>
                        <th className="w-10 px-3 py-2.5">
                          {selectable.length > 0 && <input type="checkbox" className="h-4 w-4 accent-[var(--action)]"
                            aria-label="Выбрать все сканы на странице" checked={allSelected} disabled={deleting}
                            ref={(input) => { if (input) input.indeterminate = chosen.length > 0 && !allSelected; }}
                            onChange={(e) => setSelected(new Set(e.target.checked ? selectable : []))} />}
                        </th>
                        <th className="py-2.5 pr-4">Скан</th>
                        <th className="px-3">Статус</th><th className="px-3">Находки</th><th className="px-3">Время</th>
                        <th className="px-3">Стоимость</th><th className="px-3">Завершён</th><th className="px-3"><span className="sr-only">Действия</span></th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-white/10">
                      {rows.map((scan) => <HistoryRow key={scan.id} scan={scan} showOwner={showOwner}
                        selection={canModify(scan) ? { checked: selected.has(scan.id), disabled: deleting, toggle: () => toggle(scan.id) } : null}
                        canContinue={(scan.status === "failed" || scan.status === "cancelled") && canModify(scan) && continueKind(scan) !== null} />)}
                    </tbody>
                  </table>
                </div>
              )}
              {history && history.total > PAGE && (
                <div className="flex flex-wrap items-center justify-between gap-3 border-t border-white/10 px-4 py-2 text-sm text-slate-400">
                  <span>{pageRange(page, PAGE, history.total)}</span>
                  <span className="flex gap-2">
                    <Button className="h-9 w-9 !p-0" aria-label="Предыдущая страница" disabled={deleting || page === 0}
                      onClick={() => setPage((p) => p - 1)}><ChevronLeftIcon /></Button>
                    <Button className="h-9 w-9 !p-0" aria-label="Следующая страница" disabled={deleting || page + 1 >= pages}
                      onClick={() => setPage((p) => p + 1)}><ChevronRightIcon /></Button>
                  </span>
                </div>
              )}
            </Card>
          </section>
        </div>
      )}
    </div>
  );
}
