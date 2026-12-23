import { useEffect, useState } from "react";
import { api, errorMessage } from "../lib/api";
import { Button } from "./ui";

type Approval = {
  approval_id: string; agent_id: string; tool: string; summary: string;
  arguments: unknown; reason: string; expires_at: string; truncated: boolean;
};

export default function ScanApprovals({ scanId, active }: { scanId: number; active: boolean }) {
  const [pending, setPending] = useState<Approval[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [sent, setSent] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState<string | null>(null);
  useEffect(() => {
    if (!active) { setPending([]); return; }
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const { data } = await api.get<{ pending: Approval[] }>(`/api/scans/${scanId}/approvals`);
        if (alive) { setPending(data.pending); setError(null); }
      } catch (e) { if (alive) setError(errorMessage(e)); }
      if (alive) timer = setTimeout(poll, 2000);
    };
    void poll();
    return () => { alive = false; clearTimeout(timer); };
  }, [scanId, active]);
  const decide = async (id: string, approved: boolean) => {
    setBusy(id); setError(null);
    try {
      await api.post(`/api/scans/${scanId}/approvals/${id}`, { approved });
      setSent(previous => new Set([...previous, id]));
    } catch (e) { setError(errorMessage(e)); }
    finally { setBusy(null); }
  };
  if (!pending.length && !error) return null;
  return <section className="space-y-3 rounded-xl border border-amber-500/30 p-4">
    <h2 className="text-sm font-medium">Подтверждения действий</h2>
    {error && <p className="text-sm text-red-400">{error}</p>}
    {pending.map(a => <div key={a.approval_id} className="space-y-2 border-t border-white/10 pt-3">
      <p className="text-sm">{a.summary}</p>
      <p className="text-xs text-slate-400">{a.tool} · {a.agent_id} · до {new Date(a.expires_at).toLocaleTimeString()}</p>
      <p className="whitespace-pre-wrap text-sm">{a.reason}</p>
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap text-xs">{JSON.stringify(a.arguments, null, 2)}</pre>
      {a.truncated && <p className="text-sm text-amber-400">Действие показано не полностью; подтверждение недоступно.</p>}
      {sent.has(a.approval_id) ? <p className="text-sm">Решение отправлено, ожидаем ответ раннера…</p> : <div className="flex gap-2">
        <Button disabled={busy !== null || a.truncated || Date.parse(a.expires_at) <= Date.now()} onClick={() => void decide(a.approval_id, true)}>Подтвердить</Button>
        <Button disabled={busy !== null} onClick={() => void decide(a.approval_id, false)}>Отклонить</Button>
      </div>}
    </div>)}
  </section>;
}
