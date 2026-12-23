import { useEffect, useRef, useState } from "react";

import { Button, ErrorNote, Modal, Spinner } from "../ui";
import { errorMessage, getProvisionLog, provisionRunner, trustHostKey, type Runner } from "../../lib/api";
import { groupFingerprint, shortFingerprint, sshActions } from "../../lib/hostKey";

/** What the panel knows about the host's key, and what to do about it. */
export function HostKeyBlock({ runner, busy, onConfirm, onForget }: { runner: Runner; busy: boolean; onConfirm: () => void; onForget: () => void }) {
  const a = sshActions(runner);
  if (a.state === "unknown") return null;
  const pinned = runner.ssh_host_key_fingerprint;
  const pending = runner.ssh_host_key_pending_fingerprint;
  if (a.state === "pending" && pending) {
    return (
      <div data-testid="hostkey-pending" className="mt-3 rounded-lg border border-signal-warn/25 bg-signal-warn/10 px-3.5 py-3 text-xs">
        <div className="font-medium text-signal-warn">Ключ хоста не подтверждён</div>
        <div className="mt-1 break-all font-mono text-[11px] text-slate-300" title={pending}>{shortFingerprint(pending, 14)}</div>
        <p className="mt-1.5 leading-relaxed text-slate-500">Пока вы не сверите отпечаток, панель не отправит хосту ни ключ, ни пароль.</p>
        <Button className="mt-2.5 !px-3 !py-1.5 text-xs" onClick={onConfirm} disabled={!a.canConfirm || busy}>Проверить отпечаток…</Button>
      </div>
    );
  }
  if (a.state === "changed" && pinned && pending) {
    return (
      <div data-testid="hostkey-changed" role="alert" className="mt-3 rounded-lg border border-signal-bad/30 bg-signal-bad/10 px-3.5 py-3 text-xs">
        <div className="font-medium text-signal-bad">Хост показывает другой ключ</div>
        <p className="mt-1 leading-relaxed text-slate-400">
          Это бывает после переустановки сервера — и при подмене хоста. Панель не подключается и не отправляет ничего, пока вы не решите.
        </p>
        <dl className="mt-2 space-y-1 font-mono text-[11px]">
          <div className="flex gap-2"><dt className="w-16 shrink-0 text-slate-500">был</dt><dd className="break-all text-slate-300">{shortFingerprint(pinned, 14)}</dd></div>
          <div className="flex gap-2"><dt className="w-16 shrink-0 text-slate-500">сейчас</dt><dd className="break-all text-signal-bad">{shortFingerprint(pending, 14)}</dd></div>
        </dl>
        <Button variant="danger" className="mt-2.5 !px-3 !py-1.5 text-xs" onClick={onForget} disabled={!a.canForget || busy}>Сбросить старый ключ…</Button>
      </div>
    );
  }
  return (
    <div data-testid="hostkey-trusted" className="mt-3 flex items-center justify-between gap-3 text-[11px] text-slate-500">
      <span className="min-w-0 truncate" title={pinned ?? ""}>
        Ключ хоста подтверждён · <span className="font-mono text-slate-400">{runner.ssh_host_key_algorithm ?? "ssh"}</span> ·{" "}
        <span className="font-mono text-slate-400">{pinned ? shortFingerprint(pinned) : ""}</span>
      </span>
      {a.canForget && <button className="shrink-0 transition hover:text-white" onClick={onForget} disabled={busy}>Сбросить</button>}
    </div>
  );
}

/** The fingerprint is compared by a person with what the server itself says; only then is the key pinned. */
export function HostKeyModal({ runner, onClose, onDone }: { runner: Runner | null; onClose: () => void; onDone: (r: Runner) => void }) {
  const [sure, setSure] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setSure(false);
    setError(null);
    setBusy(false);
  }, [runner?.id, runner?.ssh_host_key_pending_fingerprint]);
  const fp = runner?.ssh_host_key_pending_fingerprint ?? null;

  const confirm = async () => {
    if (!runner || !fp) return;
    setBusy(true);
    setError(null);
    try {
      onDone(await trustHostKey(runner.id, fp));
    } catch (e) {
      setError(errorMessage(e));
      setBusy(false);
    }
  };

  return (
    <Modal open={runner !== null && fp !== null} onClose={onClose} title="Подтвердите ключ хоста">
      {runner && fp && (
        <div className="space-y-4" data-testid="trust-dialog">
          <p className="text-xs leading-relaxed text-slate-400">
            Панель впервые подключается к <span className="font-mono text-slate-200">{runner.ssh_user}@{runner.ssh_host}:{runner.ssh_port}</span>.
            Чтобы убедиться, что это тот сервер, сверьте отпечаток его ключа.
          </p>
          <div className="rounded-xl border border-white/10 bg-black/40 px-4 py-3">
            <div className="text-[11px] uppercase tracking-wider text-slate-600">{runner.ssh_host_key_algorithm ?? "ключ"}</div>
            <div className="mt-1.5 break-words font-mono text-sm leading-relaxed text-white" data-testid="trust-fingerprint">{groupFingerprint(fp)}</div>
          </div>
          <div className="rounded-lg border border-white/10 bg-white/5 px-3.5 py-3 text-xs leading-relaxed text-slate-400">
            Выполните <span className="font-semibold text-slate-300">на самом сервере</span> (через консоль провайдера или уже доверенный вход):
            <pre className="mt-2 overflow-x-auto rounded-md bg-black/50 px-3 py-2 font-mono text-[11px] text-slate-300">ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</pre>
            Для ключа другого типа замените файл на <span className="font-mono">ssh_host_rsa_key.pub</span> или <span className="font-mono">ssh_host_ecdsa_key.pub</span>.
            Если отпечатки <span className="text-slate-200">не совпадают</span> — не подтверждайте: возможно, вас подключают к другому узлу.
          </div>
          <label className="flex items-start gap-3 text-xs leading-relaxed text-slate-300">
            <input type="checkbox" className="mt-0.5 h-4 w-4 shrink-0 accent-[#7c5cff]" checked={sure} onChange={(e) => setSure(e.target.checked)} />
            <span>Я сверил(а) отпечаток с тем, что показывает сам сервер, и они совпадают.</span>
          </label>
          <ErrorNote message={error} />
          <div className="flex justify-end gap-2">
            <Button onClick={onClose}>Отмена</Button>
            <Button variant="primary" loading={busy} disabled={!sure} onClick={confirm}>Доверять этому хосту</Button>
          </div>
        </div>
      )}
    </Modal>
  );
}

export function ProvisionModal({ runner, onClose, onStarted }: { runner: Runner | null; onClose: () => void; onStarted: (r: Runner) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setBusy(false);
    setError(null);
  }, [runner?.id]);
  const start = async () => {
    if (!runner) return;
    setBusy(true);
    setError(null);
    try {
      onStarted(await provisionRunner(runner.id));
    } catch (e) {
      setError(errorMessage(e));
      setBusy(false);
    }
  };
  return (
    <Modal open={runner !== null} onClose={onClose} title="Установить на хост">
      {runner && (
        <div className="space-y-4" data-testid="provision-dialog">
          <p className="text-xs leading-relaxed text-slate-400">
            Панель зайдёт на <span className="font-mono text-slate-200">{runner.ssh_user}@{runner.ssh_host}</span>, посмотрит, чего не хватает, и установит <span className="text-slate-200">только это</span>:
          </p>
          <ul className="space-y-1.5 text-xs leading-relaxed text-slate-300">
            <li>· <span className="text-white">Docker</span> — официальным скриптом get.docker.com, пользователь добавляется в группу <span className="font-mono">docker</span></li>
            <li>· <span className="text-white">python3, util-linux</span> — из пакетов дистрибутива, если их нет</li>
            <li>· <span className="text-white">uv и Strix</span> — для этого пользователя, версия зафиксирована</li>
            <li>· <span className="text-white">EnIGMA</span> — CTF-агент для вкладки «Агент», ставится в <span className="font-mono">~/.local/bin/oreshnik-enigma</span> вместе со Strix</li>
            <li>· <span className="text-white">Код</span> — Node.js 22, Codex CLI и agentd в <span className="font-mono">~/oreshnik/agent</span>, без прав root</li>
            <li>· образ песочницы Strix — загружается заранее (он большой)</li>
          </ul>
          <p className="rounded-lg border border-signal-warn/25 bg-signal-warn/10 px-3.5 py-2.5 text-xs leading-relaxed text-signal-warn">
            Системные пакеты ставятся только на Debian/Ubuntu и требуют root или sudo без пароля. Установщики выполняются с правами этого пользователя;
            каждый шаг и его вывод попадают в журнал. Если шаги «Кода» не удадутся, раннер останется готовым для сканов — установку можно повторить.
          </p>
          <ErrorNote message={error} />
          <div className="flex justify-end gap-2">
            <Button onClick={onClose}>Отмена</Button>
            <Button variant="primary" loading={busy} onClick={start}>Установить</Button>
          </div>
        </div>
      )}
    </Modal>
  );
}

/** The installation log: polled while it runs, then left as it ended. */
export function ProvisionLogPanel({ runnerId, running }: { runnerId: number; running: boolean }) {
  const [log, setLog] = useState("");
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLPreElement>(null);

  useEffect(() => {
    let alive = true;
    const load = () =>
      getProvisionLog(runnerId)
        .then((r) => alive && (setLog(r.log), setError(null)))
        .catch((e) => alive && setError(errorMessage(e)));
    void load();
    if (!running) return () => { alive = false; };
    const id = setInterval(() => !document.hidden && void load(), 2000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [runnerId, running]);

  useEffect(() => {
    const el = box.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [log]);

  return (
    <div className="mt-3" data-testid="provision-log">
      <div className="mb-1.5 flex items-center justify-between text-[11px] uppercase tracking-wider text-slate-600">
        <span>{running ? "Журнал установки · идёт" : "Журнал последней установки"}</span>
        {running && <Spinner className="h-3 w-3" />}
      </div>
      <pre ref={box} className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-white/10 bg-black/50 px-3 py-2.5 font-mono text-[11px] leading-relaxed text-slate-300">
        {log || (error ? "" : "…")}
      </pre>
      <ErrorNote message={error} />
    </div>
  );
}
