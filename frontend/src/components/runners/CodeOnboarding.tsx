import { useState, type ReactNode } from "react";

import { Badge, Button, Card, ErrorNote, StatusDot } from "../ui";
import RunnerFormModal from "./RunnerFormModal";
import { HostKeyModal, ProvisionLogPanel, ProvisionModal } from "./RunnerModals";
import { checkRunner, errorMessage, forgetHostKey, type Runner } from "../../lib/api";
import { authLabel, shortFingerprint, sshActions } from "../../lib/hostKey";
import { confirm } from "../../lib/confirm";

function Step({ done, active, n, title, children }: { done: boolean; active: boolean; n: number; title: string; children?: ReactNode }) {
  return (
    <div className="flex gap-3">
      <span
        className={
          "mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold " +
          (done ? "bg-signal-ok/20 text-signal-ok" : active ? "bg-accent/20 text-accent-soft" : "bg-white/5 text-slate-500")
        }
      >
        {done ? "✓" : n}
      </span>
      <div className="min-w-0 flex-1">
        <div className={done ? "text-xs font-medium text-slate-300" : active ? "text-xs font-medium text-white" : "text-xs font-medium text-slate-500"}>{title}</div>
        {children && <div className="mt-1.5">{children}</div>}
      </div>
    </div>
  );
}

/** Onboarding on the «Код» page: add an SSH runner, confirm its host key, install it. */
export default function CodeOnboarding({ runners, reload }: { runners: Runner[]; reload: () => Promise<void> }) {
  const [formOpen, setFormOpen] = useState(false);
  const [trusting, setTrusting] = useState<Runner | null>(null);
  const [installing, setInstalling] = useState<Runner | null>(null);
  const [acting, setActing] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const ssh = runners.filter((r) => r.kind === "ssh");

  const run = async (r: Runner, fn: () => Promise<unknown>) => {
    setActing(r.id);
    setError(null);
    try {
      await fn();
      await reload();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setActing(null);
    }
  };

  const check = (r: Runner) => run(r, () => checkRunner(r.id));
  const forget = async (r: Runner) => {
    if (!await confirm(`Сбросить подтверждённый ключ хоста «${r.name}»? Следующая проверка покажет новый отпечаток для подтверждения.`)) return;
    await run(r, () => forgetHostKey(r.id));
  };

  return (
    <Card className="mx-auto max-w-3xl p-6" data-testid="code-onboarding">
      <h2 className="text-base font-semibold text-white">Установите раннер для «Кода»</h2>
      <p className="mt-1.5 text-xs leading-relaxed text-slate-400">
        «Код» выполняется на вашем собственном SSH-раннере. Добавьте хост, подтвердите отпечаток его ключа и нажмите «Установить» — панель
        поставит туда Docker, Strix, EnIGMA и «Код» (Node.js, Codex CLI, agentd) без прав root для шагов «Кода». После установки эта страница откроется сама.
      </p>

      {ssh.length === 0 ? (
        <div className="mt-5 flex flex-col items-start gap-3 rounded-xl border border-white/10 bg-white/[0.02] p-4">
          <Step done={false} active n={1} title="Добавьте SSH-раннер">
            <p className="text-xs leading-relaxed text-slate-500">Нужны адрес хоста, пользователь и приватный ключ или пароль для входа.</p>
          </Step>
          <Button variant="primary" onClick={() => setFormOpen(true)}>+ Добавить SSH-раннер</Button>
        </div>
      ) : (
        <div className="mt-5 space-y-4">
          {ssh.map((r) => {
            const a = sshActions(r);
            const pending = r.ssh_host_key_pending_fingerprint;
            const keyDone = a.state === "trusted";
            const keyReady = keyDone;
            const installed = r.kind === "ssh" && r.status === "online" && r.agent_installed;
            const provisioning = r.status === "provisioning" || r.is_provisioning;
            return (
              <div key={r.id} className="rounded-xl border border-white/10 bg-white/[0.02] p-4" data-testid={`onboarding-runner-${r.id}`}>
                <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="truncate text-sm font-medium text-white">{r.name}</div>
                    <div className="mt-0.5 truncate font-mono text-[11px] text-slate-500">
                      {r.ssh_user}@{r.ssh_host}:{r.ssh_port}
                      <span className="ml-2 font-sans">· вход: {authLabel(r)}</span>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 text-xs text-slate-400">
                    <StatusDot tone={r.status === "online" ? "ok" : r.status === "provisioning" ? "warn" : r.status === "error" ? "bad" : "muted"} />
                    {r.status === "online" ? "online" : r.status === "provisioning" ? "установка" : r.status === "error" ? "ошибка" : "offline"}
                    {installed && <Badge tone="ok">Код установлен</Badge>}
                  </div>
                </div>

                <div className="space-y-4">
                  <Step done active={false} n={1} title="Раннер добавлен" />

                  <Step done={keyDone} active={!keyDone} n={2} title="Подтвердите ключ хоста">
                    {keyDone ? (
                      <p className="text-[11px] text-slate-500">
                        Отпечаток подтверждён: <span className="font-mono text-slate-400">{r.ssh_host_key_fingerprint ? shortFingerprint(r.ssh_host_key_fingerprint, 12) : ""}</span>
                      </p>
                    ) : a.state === "pending" && pending ? (
                      <div className="space-y-2">
                        <p className="text-[11px] leading-relaxed text-slate-500">
                          Хост показал ключ <span className="font-mono text-slate-300">{shortFingerprint(pending, 12)}</span>. Сверьте отпечаток с сервером и подтвердите — только после этого панель отправит учётные данные.
                        </p>
                        <Button variant="primary" className="!px-3 !py-1.5 text-xs" onClick={() => setTrusting(r)}>Подтвердить отпечаток…</Button>
                      </div>
                    ) : a.state === "changed" ? (
                      <div className="space-y-2">
                        <p className="text-[11px] leading-relaxed text-signal-warn">Хост показывает другой ключ, чем подтверждённый. Если сервер переустанавливали, сбросьте старый ключ.</p>
                        <Button variant="danger" className="!px-3 !py-1.5 text-xs" loading={acting === r.id} onClick={() => void forget(r)}>Сбросить старый ключ…</Button>
                      </div>
                    ) : (
                      <div className="space-y-2">
                        <p className="text-[11px] leading-relaxed text-slate-500">Панель ещё не смотрела на хост. Проверьте его — покажется отпечаток ключа.</p>
                        <Button className="!px-3 !py-1.5 text-xs" loading={acting === r.id} onClick={() => void check(r)}>Проверить хост</Button>
                      </div>
                    )}
                  </Step>

                  <Step done={installed} active={keyReady && !installed} n={3} title={installed ? "«Код» установлен" : "Установите раннер и «Код»"}>
                    {provisioning ? (
                      <ProvisionLogPanel runnerId={r.id} running />
                    ) : installed ? (
                      <p className="text-[11px] leading-relaxed text-slate-500">Раннер готов: сканы и «Код» будут выполняться на нём.</p>
                    ) : keyReady ? (
                      <div className="space-y-2">
                        {r.status_detail && <p className="text-[11px] leading-relaxed text-slate-500">{r.status_detail}</p>}
                        <div className="flex flex-wrap gap-2">
                          {a.canInstall && (
                            <Button variant="primary" className="!px-3 !py-1.5 text-xs" onClick={() => setInstalling(r)}>Установить</Button>
                          )}
                          {!a.canInstall && (
                            <Button className="!px-3 !py-1.5 text-xs" loading={acting === r.id} onClick={() => void check(r)}>Проверить</Button>
                          )}
                          {r.has_provision_log && r.status !== "online" && (
                            <details className="w-full">
                              <summary className="cursor-pointer text-[11px] text-slate-500">Журнал последней установки</summary>
                              <ProvisionLogPanel runnerId={r.id} running={false} />
                            </details>
                          )}
                        </div>
                      </div>
                    ) : (
                      <p className="text-[11px] text-slate-500">Подтвердите ключ хоста — после этого станет доступна установка.</p>
                    )}
                  </Step>
                </div>
              </div>
            );
          })}
          <div className="flex justify-end">
            <Button className="!px-3 !py-1.5 text-xs" onClick={() => setFormOpen(true)}>+ Добавить ещё SSH-раннер</Button>
          </div>
        </div>
      )}

      <ErrorNote message={error} />

      <RunnerFormModal open={formOpen} editing={null} defaultKind="ssh" onClose={() => setFormOpen(false)} onSaved={() => { setFormOpen(false); void reload(); }} />
      <HostKeyModal runner={trusting} onClose={() => setTrusting(null)} onDone={() => { setTrusting(null); void reload(); }} />
      <ProvisionModal runner={installing} onClose={() => setInstalling(null)} onStarted={() => { setInstalling(null); void reload(); }} />
    </Card>
  );
}
