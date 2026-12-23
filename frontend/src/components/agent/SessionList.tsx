import clsx from "clsx";
import { useState } from "react";

import { agoRu, filterSessions, sessionCounts, turnsRu, type SessionFilter } from "../../lib/agentSessions";
import type { AgentSession } from "../../lib/api";
import { CloseIcon, SearchIcon } from "./icons";

const FILTERS: { id: SessionFilter; label: string }[] = [
  { id: "all", label: "Все" },
  { id: "running", label: "Работают" },
  { id: "error", label: "С ошибкой" },
];

function SessionCard({ session: s, active, onSelect, onRemove }: { session: AgentSession; active: boolean; onSelect: () => void; onRemove: () => void }) {
  const running = s.status === "running";
  const failed = Boolean(s.last_error);
  return (
    <div
      className={clsx("code-history-item group relative", active && "code-history-selected")}
    >
      <button type="button" className="flex w-full flex-col gap-1 px-2.5 py-2.5 text-left" onClick={onSelect} aria-current={active ? "true" : undefined}>
        <span className="flex items-center gap-2">
          <span className="relative flex h-2 w-2 shrink-0">
            <span className={clsx("relative h-2 w-2", failed && !running ? "rounded-sm bg-signal-bad" : "rounded-full", running ? "bg-signal-ok" : !failed && "bg-slate-500")} />
          </span>
          <span className={clsx("min-w-0 flex-1 truncate pr-4 text-sm font-semibold", active ? "text-white" : "text-slate-100")}>{s.title}</span>
        </span>
        <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-slate-400">
          <span className={clsx(running ? "text-signal-ok" : failed ? "text-signal-bad" : "")}>
            {running ? "работает" : failed ? "ошибка" : agoRu(s.updated_at, Date.now())}
          </span>
          <span>{turnsRu(s.turn_count)}</span>
        </span>
        {failed && <span className="line-clamp-2 text-[11px] text-signal-bad [overflow-wrap:anywhere]">{s.last_error}</span>}
      </button>
      <button
        type="button"
        title="Удалить сессию"
        aria-label={`Удалить сессию «${s.title}»`}
        disabled={running}
        className="absolute right-2 top-2 hidden rounded-lg p-1.5 text-slate-400 hover:bg-signal-bad/10 hover:text-signal-bad focus-visible:block disabled:hidden group-hover:block group-hover:disabled:hidden"
        onClick={onRemove}
      >
        <CloseIcon className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}

/** The left column of «Агент»: search, state filters and one row per session. */
export default function SessionList({
  sessions,
  selected,
  onSelect,
  onRemove,
}: {
  sessions: AgentSession[];
  selected: number | null;
  onSelect: (id: number) => void;
  onRemove: (s: AgentSession) => void;
}) {
  const [filter, setFilter] = useState<SessionFilter>("all");
  const [query, setQuery] = useState("");
  const counts = sessionCounts(sessions);
  const shown = filterSessions(sessions, filter, query);

  return (
    <nav aria-label="Сессии агента" className="code-history-list flex flex-col gap-1.5">
      <label className="flex h-10 items-center gap-2 rounded-xl border border-white/10 bg-ink-900/60 px-3 text-slate-400 focus-within:border-accent/50">
        <SearchIcon />
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Найти задачу"
          aria-label="Найти задачу"
          className="min-w-0 flex-1 bg-transparent text-sm text-slate-100 outline-none placeholder:text-slate-500"
        />
      </label>

      <div className="flex flex-wrap gap-1.5">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            aria-pressed={filter === f.id}
            onClick={() => setFilter(f.id)}
            className={clsx(
              "rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors",
              filter === f.id ? "border-accent/45 bg-accent/15 text-white" : "border-white/10 text-slate-400 hover:bg-white/5 hover:text-slate-200"
            )}
          >
            {f.label} · {counts[f.id]}
          </button>
        ))}
      </div>

      {shown.map((s) => (
        <SessionCard key={s.id} session={s} active={s.id === selected} onSelect={() => onSelect(s.id)} onRemove={() => onRemove(s)} />
      ))}
      {shown.length === 0 && <p className="px-1 py-4 text-center text-xs text-slate-400">Под этот фильтр сессий нет.</p>}
    </nav>
  );
}
