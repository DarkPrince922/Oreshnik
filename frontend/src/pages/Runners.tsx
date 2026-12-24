import { motion } from "framer-motion";
import { useCallback, useEffect, useState } from "react";

import { Badge, Button, Card, EmptyState, ErrorNote, PageHeader, Spinner, StatusDot, relativeTime, rise, stagger } from "../components/ui";
import RunnerFormModal from "../components/runners/RunnerFormModal";
import { HostKeyBlock, HostKeyModal, ProvisionLogPanel, ProvisionModal } from "../components/runners/RunnerModals";
import {
  checkRunner,
  deleteRunner,
  errorMessage,
  forgetHostKey,
  listRunners,
  type Runner,
  type RunnerKind,
  type RunnerStatus,
} from "../lib/api";
import { useAuth } from "../lib/auth";
import { authLabel, sshActions } from "../lib/hostKey";
import { limitsLine } from "../lib/runnerLimits";
import { confirm } from "../lib/confirm";

const KIND_LABEL: Record<RunnerKind, string> = { mock: "Mock", local: "Локальный", ssh: "SSH" };
const STATUS: Record<RunnerStatus, { label: string; tone: "ok" | "warn" | "bad" | "muted" }> = {
  online: { label: "online", tone: "ok" },
  offline: { label: "offline", tone: "muted" },
  provisioning: { label: "установка", tone: "warn" },
  error: { label: "ошибка", tone: "bad" },
};

export default function Runners() {
  const { user } = useAuth();
  const canLocal = user?.role === "admin" || user?.local_runner_access === true;
  const [runners, setRunners] = useState<Runner[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [checking, setChecking] = useState<number | null>(null);
  const [deleting, setDeleting] = useState<number | null>(null);
  const [trusting, setTrusting] = useState<Runner | null>(null);
  const [installing, setInstalling] = useState<Runner | null>(null);
  const [logOpen, setLogOpen] = useState<Record<number, boolean>>({});
  const [acting, setActing] = useState<number | null>(null);

  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState<Runner | null>(null);

  const reload = useCallback(async () => {
    try {
      setRunners(await listRunners());
      setError(null);
    } catch (e) {
      setError(errorMessage(e));
    }
  }, []);
  useEffect(() => {
    void reload();
  }, [reload]);

  // While a host is being installed, its status changes under us: keep the list fresh.
  const anyProvisioning = runners?.some((r) => r.is_provisioning) ?? false;
  useEffect(() => {
    if (!anyProvisioning) return;
    const id = setInterval(() => !document.hidden && void reload(), 3000);
    return () => clearInterval(id);
  }, [anyProvisioning, reload]);

  const replace = (updated: Runner) => setRunners((list) => list?.map((x) => (x.id === updated.id ? updated : x)) ?? null);
  const forget = async (r: Runner) => {
    if (!await confirm(`Сбросить подтверждённый ключ хоста «${r.name}»? Следующая проверка покажет новый отпечаток для подтверждения.`)) return;
    setActing(r.id);
    try {
      replace(await forgetHostKey(r.id));
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setActing(null);
    }
  };

  const openCreate = () => {
    setEditing(null);
    setOpen(true);
  };
  const openEdit = (r: Runner) => {
    setEditing(r);
    setOpen(true);
  };

  const check = async (r: Runner) => {
    setChecking(r.id);
    try {
      const updated = await checkRunner(r.id);
      setRunners((list) => list?.map((x) => (x.id === updated.id ? updated : x)) ?? null);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setChecking(null);
    }
  };

  const remove = async (r: Runner) => {
    if (!await confirm(`Удалить раннер «${r.name}»?`)) return;
    setDeleting(r.id);
    try {
      await deleteRunner(r.id);
      await reload();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setDeleting(null);
    }
  };

  const own = runners?.filter((r) => r.is_own) ?? [];
  const foreign = runners?.filter((r) => !r.is_own) ?? [];

  return (
    <>
      <PageHeader
        title="Раннеры"
        subtitle="Ваши машины для сканов Strix и «Кода»: симуляция, этот сервер или удалённые хосты по SSH."
        action={<Button variant="primary" onClick={openCreate}>+ Новый раннер</Button>}
      />
      <ErrorNote message={error} />

      {runners === null && !error && <div className="flex justify-center py-20"><Spinner className="h-6 w-6" /></div>}

      {runners !== null && own.length === 0 && (
        <EmptyState
          title="У вас нет раннеров"
          text="Добавьте SSH-раннер и установите его, чтобы запускать сканы и открыть «Код»."
          action={<Button variant="primary" onClick={openCreate}>Добавить раннер</Button>}
        />
      )}

      {own.length > 0 && (
        <motion.div variants={stagger} initial="hidden" animate="show" className="grid gap-4 [grid-template-columns:repeat(auto-fit,minmax(22rem,1fr))] [&>*]:max-w-[44rem]">
          {own.map((r) => {
            const st = STATUS[r.status];
            const localForbidden = r.kind === "local" && !canLocal;
            return (
              <motion.div key={r.id} variants={rise} data-testid={`runner-${r.id}`}>
                <Card className="flex h-full flex-col p-5 transition-colors hover:border-accent/30">
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <h3 className="truncate text-sm font-semibold text-white">{r.name}</h3>
                      {r.kind === "ssh" && r.ssh_host && (
                        <p className="mt-0.5 truncate font-mono text-xs text-slate-500">
                          {r.ssh_user}@{r.ssh_host}:{r.ssh_port}
                          <span className="ml-2 font-sans text-slate-600" data-testid="auth-label">· вход: {authLabel(r)}</span>
                        </p>
                      )}
                    </div>
                    <div className="flex shrink-0 flex-wrap justify-end gap-1.5">
                      {r.kind === "ssh" && r.agent_installed && <Badge tone="ok">Код</Badge>}
                      {r.kind === "ssh" && r.enigma_installed && <Badge tone="ok">EnIGMA</Badge>}
                      {localForbidden && <Badge tone="warn">запрещён</Badge>}
                      <Badge tone="accent">{KIND_LABEL[r.kind]}</Badge>
                    </div>
                  </div>

                  <div className="mt-4 flex items-center gap-2 text-sm text-slate-300">
                    <StatusDot tone={st.tone} />
                    {st.label}
                    <span className="text-xs text-slate-600">
                      · {r.last_seen_at ? `в сети ${relativeTime(r.last_seen_at)}` : "ещё не был в сети"}
                    </span>
                  </div>
                  {localForbidden && <p className="mt-2 text-xs leading-relaxed text-signal-warn">Локальный раннер запрещён администратором — используйте SSH-раннер.</p>}
                  {r.status_detail && <p className="mt-2 text-xs leading-relaxed text-slate-500">{r.status_detail}</p>}
                  <p className="mt-2 text-[11px] text-slate-500" data-testid="limits">{limitsLine(r)}</p>

                  {r.kind === "ssh" && (
                    <HostKeyBlock runner={r} busy={acting === r.id} onConfirm={() => setTrusting(r)} onForget={() => forget(r)} />
                  )}
                  {r.kind === "ssh" && (r.status === "provisioning" || (logOpen[r.id] && r.has_provision_log)) && (
                    <ProvisionLogPanel runnerId={r.id} running={r.status === "provisioning"} />
                  )}

                  <div className="mt-5 flex flex-wrap gap-2 pt-1">
                    <Button loading={checking === r.id} disabled={r.status === "provisioning" || localForbidden} onClick={() => check(r)} className="flex-1">Проверить</Button>
                    {r.kind === "ssh" && sshActions(r).canInstall && (
                      <Button variant="primary" onClick={() => setInstalling(r)}>Установить</Button>
                    )}
                    {r.kind === "ssh" && r.has_provision_log && r.status !== "provisioning" && (
                      <Button onClick={() => setLogOpen((o) => ({ ...o, [r.id]: !o[r.id] }))}>{logOpen[r.id] ? "Скрыть журнал" : "Журнал"}</Button>
                    )}
                    <Button disabled={r.status === "provisioning" || localForbidden} onClick={() => openEdit(r)}>Изменить</Button>
                    <Button variant="danger" loading={deleting === r.id} onClick={() => remove(r)}>✕</Button>
                  </div>
                </Card>
              </motion.div>
            );
          })}
        </motion.div>
      )}

      {foreign.length > 0 && (
        <section className="mt-10" aria-label="Раннеры пользователей">
          <div className="mb-3">
            <h2 className="text-sm font-semibold text-white">Раннеры пользователей</h2>
            <p className="mt-1 text-xs text-slate-500">Только статус: управлять чужими раннерами и использовать их нельзя.</p>
          </div>
          <motion.div variants={stagger} initial="hidden" animate="show" className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(18rem,1fr))]">
            {foreign.map((r) => {
              const st = STATUS[r.status];
              return (
                <motion.div key={r.id} variants={rise} data-testid={`foreign-runner-${r.id}`}>
                  <Card className="p-4">
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <h3 className="truncate text-sm font-medium text-white">{r.name}</h3>
                        <p className="mt-0.5 truncate text-xs text-slate-500">{r.owner_email ?? "—"}</p>
                      </div>
                      <Badge tone="accent">{KIND_LABEL[r.kind]}</Badge>
                    </div>
                    <div className="mt-3 flex items-center gap-2 text-xs text-slate-300">
                      <StatusDot tone={st.tone} />
                      {st.label}
                      {r.last_seen_at && <span className="text-slate-600">· в сети {relativeTime(r.last_seen_at)}</span>}
                    </div>
                    {r.status_detail && <p className="mt-1.5 text-[11px] leading-relaxed text-slate-500">{r.status_detail}</p>}
                  </Card>
                </motion.div>
              );
            })}
          </motion.div>
        </section>
      )}

      <HostKeyModal
        runner={trusting}
        onClose={() => setTrusting(null)}
        onDone={(r) => {
          replace(r);
          setTrusting(null);
        }}
      />
      <ProvisionModal
        runner={installing}
        onClose={() => setInstalling(null)}
        onStarted={(r) => {
          replace(r);
          setInstalling(null);
          void reload();
        }}
      />
      <RunnerFormModal
        open={open}
        editing={editing}
        onClose={() => setOpen(false)}
        onSaved={() => {
          setOpen(false);
          void reload();
        }}
      />
    </>
  );
}
