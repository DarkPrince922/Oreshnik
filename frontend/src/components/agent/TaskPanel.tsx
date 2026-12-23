import clsx from "clsx";
import { useEffect, useState } from "react";

import { formatTokens, goalResumable, goalStatusLabel, type FeedEntry } from "../../lib/agentModel";
import { downloadAgentFile, errorMessage, listAgentFiles, type AgentFileEntry, type AgentSession } from "../../lib/api";
import { formatBytes } from "../../lib/files";
import { Badge, Button, ErrorNote } from "../ui";

export default function TaskPanel({
  session, feed, running, waiting, finished, filesVersion, onFiles, onOpenFile, onApproval, onStop,
  onGoalSet, onGoalResume, onGoalClear,
}: {
  session: AgentSession;
  feed: FeedEntry[];
  running: boolean;
  waiting: boolean;
  finished: boolean;
  filesVersion: number;
  onFiles: () => void;
  onOpenFile: (path: string) => void;
  onApproval: () => void;
  onStop: () => void;
  onGoalSet: () => void;
  onGoalResume: () => void;
  onGoalClear: () => void;
}) {
  const [files, setFiles] = useState<AgentFileEntry[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<string | null>(null);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let alive = true;
    const timer = window.setTimeout(async () => {
      try {
        const listing = await listAgentFiles(session.id);
        if (!alive) return;
        setFiles(listing.entries.filter((entry) => !entry.dir)
          .sort((a, b) => (b.modified ?? 0) - (a.modified ?? 0) || a.name.localeCompare(b.name)));
        setListError(null);
      } catch (e) {
        if (alive) setListError(errorMessage(e));
      }
    }, 250);
    return () => { alive = false; window.clearTimeout(timer); };
  }, [session.id, running, filesVersion, reload]);

  const download = async (path: string) => {
    setDownloadError(null);
    setDownloading(path);
    try {
      await downloadAgentFile(session.id, path);
    } catch (e) {
      setDownloadError(errorMessage(e));
    } finally {
      setDownloading(null);
    }
  };

  const lastPlan = [...feed].reverse().find((entry) => entry.type === "plan");
  const task = feed.find((entry) => entry.type === "user" && !entry.steer);
  const statusLabel = waiting ? "Ждёт ответа" : running ? "В процессе" :
    session.last_error ? "Ошибка" : finished ? "Ход завершён" : "Готов к работе";
  const tone = waiting ? "warn" : running ? "accent" : session.last_error ? "bad" : finished ? "ok" : "muted";
  const goal = session.goal;
  const folderFiles = files?.slice(0, 5);

  return (
    <aside className="code-task-panel code-pane" aria-label="Ход работы">
      <header className="code-panel-heading">
        <h2 className="text-sm font-semibold">Ход работы</h2>
        <Badge tone={tone}>{statusLabel}</Badge>
      </header>

      {waiting && (
        <div className="code-task-section bg-[var(--warn-bg)]">
          <p className="text-xs font-medium text-signal-warn">Codex ждёт вашего подтверждения или ответа.</p>
          <Button className="mt-2 !text-xs" onClick={onApproval}>К запросу</Button>
        </div>
      )}

      <section className="code-task-section" aria-label="Цель задачи">
        <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-xs font-semibold">{goal ? "Цель" : "Задача"}</h3>
          {!goal && !running && <button type="button" className="text-xs text-accent-soft hover:underline" onClick={onGoalSet}>Поставить цель</button>}
        </div>
        {goal ? (
          <>
            <p className="line-clamp-4 break-words text-sm" title={goal.objective}>{goal.objective}</p>
            <p className="mt-1 text-xs text-slate-400">
              {goalStatusLabel(goal.status)} · {formatTokens(goal.tokens_used)}{goal.token_budget ? ` / ${formatTokens(goal.token_budget)}` : ""} токенов
            </p>
            {!running && (
              <div className="mt-2 flex gap-2">
                {goalResumable(goal, "idle") && <Button className="!text-xs" onClick={onGoalResume}>Продолжить</Button>}
                <Button className="!text-xs" onClick={onGoalClear}>Снять</Button>
              </div>
            )}
          </>
        ) : <p className="line-clamp-4 whitespace-pre-wrap break-words text-sm text-slate-400">{task?.type === "user" ? task.text : "Задайте задачу в диалоге."}</p>}
      </section>

      <section className="code-task-section" aria-label="План Codex">
        <div className="mb-2 flex items-center justify-between gap-2">
          <h3 className="text-xs font-semibold">Последний план Codex</h3>
          {!!lastPlan?.steps.length && (
            <span className="shrink-0 text-[11px] tabular-nums text-slate-400">
              {lastPlan.steps.filter((step) => step.completed).length} из {lastPlan.steps.length}
            </span>
          )}
        </div>
        {lastPlan?.explanation && <p className="mb-2 whitespace-pre-wrap break-words text-xs text-slate-400">{lastPlan.explanation}</p>}
        {lastPlan?.steps.length ? (
          <ol className="space-y-0.5">
            {lastPlan.steps.map((step, index) => (
              <li key={index} aria-current={running && step.inProgress ? "step" : undefined}
                className={clsx("flex gap-2 rounded px-2 py-1.5 text-xs", running && step.inProgress && "code-plan-current")}>
                <span aria-hidden="true" className={clsx("w-3 shrink-0", step.completed ? "text-signal-ok" : "text-accent-soft")}>
                  {step.completed ? "✓" : running && step.inProgress ? "●" : "○"}
                </span>
                <span className="min-w-0 break-words">
                  {step.text}<span className="sr-only">{step.completed ? " · завершён" : running && step.inProgress ? " · выполняется" : " · не завершён"}</span>
                </span>
              </li>
            ))}
          </ol>
        ) : <p className="text-xs text-slate-400">Codex пока не прислал план.</p>}
      </section>

      <section className="code-task-section" aria-label="Файлы задачи">
        <div className="mb-2 flex items-center justify-between gap-2">
          <h3 className="text-xs font-semibold">Файлы задачи</h3>
          <button type="button" className="text-xs text-accent-soft hover:underline" onClick={onFiles}>Все файлы</button>
        </div>
        {listError ? (
          <>
            <ErrorNote message={listError} />
            <Button className="mt-1 !text-xs" onClick={() => setReload((n) => n + 1)}>Обновить</Button>
          </>
        ) : files === null ? <p className="text-xs text-slate-400">Загружаем файлы…</p>
          : folderFiles?.length === 0 ? <p className="text-xs text-slate-400">В рабочей папке пока нет файлов.</p> : null}
        <ErrorNote message={downloadError} />
        {folderFiles?.map((file) => (
          <div key={file.name} className="flex items-center justify-between gap-2 border-b border-[var(--border)] py-2 last:border-b-0">
            <button type="button" className="min-w-0 flex-1 truncate text-left font-mono text-xs text-accent-soft hover:underline"
              title={file.name} onClick={() => onOpenFile(file.name)}>{file.name}</button>
            {file.size !== null && <span className="shrink-0 text-[10px] text-slate-400">{formatBytes(file.size)}</span>}
            <Button className="shrink-0 !px-2 !py-1 !text-[11px]" title={`Скачать ${file.name}`} disabled={downloading !== null}
              loading={downloading === file.name} onClick={() => void download(file.name)}>Скачать</Button>
          </div>
        ))}
      </section>

      <details className="code-task-section">
        <summary className="cursor-pointer text-xs font-medium text-slate-400">Статистика сессии</summary>
        <dl className="mt-2 grid grid-cols-[1fr_auto] gap-y-1 text-xs">
          <dt>Ходы</dt><dd>{session.turn_count}</dd>
          <dt>Токены на входе</dt><dd>{formatTokens(session.tokens_in)}</dd>
          <dt>Токены на выходе</dt><dd>{formatTokens(session.tokens_out)}</dd>
        </dl>
      </details>

      {running && (
        <div className="code-task-stop">
          <Button variant="danger" className="!text-xs" disabled={session.cancel_requested} onClick={onStop}>Остановить ход</Button>
        </div>
      )}
    </aside>
  );
}
