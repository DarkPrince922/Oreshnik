import clsx from "clsx";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { Badge, Button, Card, EmptyState, ErrorNote, Field, PageHeader, Spinner, relativeTime } from "../components/ui";
import {
  createEnigmaSession, deleteEnigmaSession, errorMessage, getEnigmaSession, listEnigmaEvents, listEnigmaHosts, listEnigmaSessions,
  listProfiles, startEnigmaSession, stopEnigmaSession, type EnigmaCategory, type EnigmaEvent, type EnigmaHost, type EnigmaSession,
  type LLMProfile,
} from "../lib/api";
import { useAuth } from "../lib/auth";
import { confirm } from "../lib/confirm";

const STATUS_TONE = { idle: "muted", running: "accent", done: "ok", failed: "bad", stopped: "warn" } as const;
const STATUS_LABEL = { idle: "не запущена", running: "работает", done: "решено", failed: "ошибка", stopped: "остановлена" } as const;
const CATEGORIES: { value: EnigmaCategory; label: string }[] = [
  { value: "misc", label: "Misc" }, { value: "pwn", label: "Pwn" }, { value: "web", label: "Web" }, { value: "crypto", label: "Crypto" },
  { value: "rev", label: "Reverse" }, { value: "forensics", label: "Forensics" }, { value: "stego", label: "Stego" }, { value: "osint", label: "OSINT" },
];

type Attachment = { name: string; content_b64: string };

const EMPTY_FORM = {
  challenge_name: "", category: "misc" as EnigmaCategory, description: "", server_info: "", flag_format: "flag{...}",
  max_turns: "40", runner_id: "local", llm_profile_id: "", llm_model: "", title: "",
};

function bytesLabel(n: number): string {
  return n > 1_000_000 ? `${(n / 1_000_000).toFixed(1)} МБ` : `${Math.max(1, Math.round(n / 1024))} КБ`;
}

/** «Агент»: EnIGMA — автономный CTF-агент. По умолчанию работает на локальном сервере панели, при желании — на SSH-раннере со Strix. */
export default function EnigmaPage() {
  const { user, hasRole } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const allowed = hasRole("admin") || user?.agent_access === true;
  const [hosts, setHosts] = useState<EnigmaHost[]>([]);
  const [profiles, setProfiles] = useState<LLMProfile[]>([]);
  const [sessions, setSessions] = useState<EnigmaSession[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [session, setSession] = useState<EnigmaSession | null>(null);
  const [events, setEvents] = useState<EnigmaEvent[]>([]);
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState(EMPTY_FORM);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const eventsBox = useRef<HTMLDivElement>(null);
  const lastSeq = useRef(-1);

  const loadSessions = useCallback(async () => {
    try {
      const list = await listEnigmaSessions();
      setSessions(list);
      return list;
    } catch (e) {
      setError(errorMessage(e));
      return [];
    }
  }, []);

  useEffect(() => {
    if (!allowed) return;
    let alive = true;
    const boot = async () => {
      try {
        const [h, p, s] = await Promise.all([listEnigmaHosts(), listProfiles(), listEnigmaSessions()]);
        if (!alive) return;
        setHosts(h);
        setProfiles(p.filter((item) => item.provider !== "claude"));
        setSessions(s);
        setLoaded(true);
        const incoming = location.state as { sessionId?: number; notice?: string | null } | null;
        if (incoming?.notice) setError(incoming.notice);
        const wanted = typeof incoming?.sessionId === "number" && s.some((item) => item.id === incoming.sessionId)
          ? incoming.sessionId
          : s[0]?.id ?? null;
        if (wanted !== null) setSelectedId(wanted);
        if (incoming) navigate(location.pathname, { replace: true, state: null });
      } catch (e) {
        if (alive) {
          setError(errorMessage(e));
          setLoaded(true);
        }
      }
    };
    void boot();
    return () => { alive = false; };
  }, [allowed]);

  const loadSession = useCallback(async (id: number, after = -1) => {
    try {
      const [s, ev] = await Promise.all([getEnigmaSession(id), listEnigmaEvents(id, after)]);
      setSession(s);
      if (ev.length > 0) {
        setEvents((prev) => {
          const merged = after < 0 ? ev : [...prev, ...ev];
          const seen = new Set<number>();
          return merged.filter((item) => (seen.has(item.seq) ? false : (seen.add(item.seq), true)));
        });
        lastSeq.current = Math.max(lastSeq.current, ...ev.map((item) => item.seq));
      }
      setSessions((prev) => prev.map((item) => (item.id === id ? s : item)));
      return s;
    } catch (e) {
      setError(errorMessage(e));
      return null;
    }
  }, []);

  useEffect(() => {
    if (selectedId === null) return;
    setEvents([]);
    lastSeq.current = -1;
    setSession(null);
    void loadSession(selectedId, -1);
  }, [selectedId, loadSession]);

  // Follow a running session: poll events and the session row.
  useEffect(() => {
    if (!session || session.status !== "running") return;
    let alive = true;
    const tick = async () => {
      if (!alive) return;
      await loadSession(session.id, lastSeq.current);
    };
    const id = setInterval(tick, 1200);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [session?.id, session?.status, loadSession]);

  useEffect(() => {
    if (eventsBox.current) eventsBox.current.scrollTop = eventsBox.current.scrollHeight;
  }, [events.length]);

  const act = async (name: string, fn: () => Promise<unknown>) => {
    setBusy(name);
    setError(null);
    try {
      const out = await fn();
      if (out && typeof out === "object" && "status" in out) {
        const updated = out as EnigmaSession;
        setSession(updated);
        setSessions((prev) => prev.map((item) => (item.id === updated.id ? updated : item)));
      }
      await loadSessions();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  const startCreate = () => {
    const first = profiles[0];
    setForm({ ...EMPTY_FORM, llm_profile_id: first ? String(first.id) : "" });
    setAttachments([]);
    setCreating(true);
    setError(null);
  };

  const pickProfile = (value: string) => {
    setForm((f) => ({ ...f, llm_profile_id: value, llm_model: "" }));
  };

  const addFiles = async (files: FileList | null) => {
    if (!files) return;
    const next: Attachment[] = [];
    for (const file of Array.from(files)) {
      if (file.size > 5_000_000) {
        setError(`Файл ${file.name} больше 5 МБ`);
        continue;
      }
      const b64 = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",", 2)[1] ?? "");
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(file);
      });
      next.push({ name: file.name, content_b64: b64 });
    }
    setAttachments((prev) => [...prev, ...next]);
  };

  const submitCreate = (e: FormEvent) => {
    e.preventDefault();
    const profile = profiles.find((p) => String(p.id) === form.llm_profile_id);
    if (!profile) {
      setError("Выберите LLM-профиль (Claude-профили не поддерживаются — нужен OpenAI-совместимый API)");
      return;
    }
    const runnerId = form.runner_id === "local" ? null : Number(form.runner_id);
    void act("create", async () => {
      const created = await createEnigmaSession({
        llm_profile_id: profile.id,
        llm_model: form.llm_model || null,
        runner_id: runnerId,
        title: form.title.trim(),
        category: form.category,
        challenge_name: form.challenge_name.trim(),
        description: form.description,
        server_info: form.server_info.trim() || null,
        flag_format: form.flag_format.trim() || "flag{...}",
        max_turns: Number(form.max_turns) || 40,
        attachments,
      });
      setCreating(false);
      setSelectedId(created.id);
      await startEnigmaSession(created.id);
      await loadSessions();
      return await loadSession(created.id, -1);
    });
  };

  const selectedProfile = profiles.find((p) => String(p.id) === form.llm_profile_id);
  const modelOptions = selectedProfile ? Array.from(new Set([selectedProfile.model, ...(selectedProfile.models || [])])) : [];

  if (!allowed) {
    return (
      <>
        <PageHeader title="Агент" subtitle="EnIGMA — автономный CTF-агент." />
        <EmptyState title="Раздел вам не включён" text="Доступ к «Агенту» даёт администратор: «Пользователи» → кнопка «Агент» у вашего аккаунта." />
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="Агент"
        subtitle="EnIGMA — автономный CTF-агент: сам разбирает задание, запускает команды в изолированной Docker-песочнице и доводит до флага. По умолчанию работает на сервере панели; можно выбрать SSH-раннер, где EnIGMA ставится вместе со Strix."
        action={<Button variant="primary" onClick={startCreate} disabled={creating}>Новая задача</Button>}
      />
      <ErrorNote message={error} />

      {!loaded && <div className="flex justify-center py-20"><Spinner className="h-6 w-6" /></div>}

      {loaded && creating && (
        <Card className="mb-5 max-w-4xl p-6">
          <form onSubmit={submitCreate} className="space-y-4">
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-semibold text-white">Новая CTF-задача</h2>
              <Button type="button" onClick={() => setCreating(false)}>Отмена</Button>
            </div>
            <div className="grid gap-4 md:grid-cols-[minmax(0,1fr)_12rem_10rem]">
              <Field label="Название задачи">
                <input className="field" required value={form.challenge_name} onChange={(e) => setForm({ ...form, challenge_name: e.target.value })} placeholder="web100 — заметки" />
              </Field>
              <Field label="Категория">
                <select className="field" value={form.category} onChange={(e) => setForm({ ...form, category: e.target.value as EnigmaCategory })}>
                  {CATEGORIES.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
                </select>
              </Field>
              <Field label="Формат флага">
                <input className="field font-mono" value={form.flag_format} onChange={(e) => setForm({ ...form, flag_format: e.target.value })} />
              </Field>
            </div>
            <Field label="Описание задания" hint="Всё, что известно из условия: текст, подсказки, ссылки.">
              <textarea className="field min-h-[7rem]" required value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} placeholder="Текст условия CTF-задачи…" />
            </Field>
            <Field label="Сервер / цель (если есть)" hint="Например, host:port или https://target — агент сможет обращаться туда из песочницы.">
              <input className="field font-mono" value={form.server_info} onChange={(e) => setForm({ ...form, server_info: e.target.value })} placeholder="203.0.113.5:1337" />
            </Field>
            <div className="grid gap-4 md:grid-cols-3">
              <Field label="Где запускать">
                <select className="field" value={form.runner_id} onChange={(e) => setForm({ ...form, runner_id: e.target.value })}>
                  {hosts.filter((h) => h.kind === "local" || h.available).map((h) => (
                    <option key={h.id ?? "local"} value={h.id === null ? "local" : String(h.id)}>{h.name}</option>
                  ))}
                </select>
              </Field>
              <Field label="LLM-профиль" hint={profiles.length === 0 ? "Нужен OpenAI-совместимый профиль (OpenAI, Grok или custom)." : undefined}>
                <select className="field" required value={form.llm_profile_id} onChange={(e) => pickProfile(e.target.value)}>
                  {profiles.length === 0 && <option value="">Нет подходящих профилей</option>}
                  {profiles.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
                </select>
              </Field>
              <Field label="Модель">
                <select className="field" value={form.llm_model} onChange={(e) => setForm({ ...form, llm_model: e.target.value })}>
                  <option value="">по умолчанию ({selectedProfile?.model ?? "—"})</option>
                  {modelOptions.map((m) => <option key={m} value={m}>{m}</option>)}
                </select>
              </Field>
            </div>
            <div className="grid gap-4 md:grid-cols-[12rem_minmax(0,1fr)]">
              <Field label="Лимит ходов" hint="Один ход — одна команда агента.">
                <input className="field" type="number" min={1} max={200} value={form.max_turns} onChange={(e) => setForm({ ...form, max_turns: e.target.value })} />
              </Field>
              <Field label="Файлы задания" hint="До 20 файлов, каждый до 5 МБ (всего до 10 МБ). Будут лежать в /work песочницы.">
                <input className="field" type="file" multiple onChange={(e) => void addFiles(e.target.files)} />
              </Field>
            </div>
            {attachments.length > 0 && (
              <div className="flex flex-wrap gap-2">
                {attachments.map((a) => (
                  <span key={a.name} className="flex items-center gap-2 rounded-lg border border-white/10 bg-white/5 px-2.5 py-1 font-mono text-xs text-slate-300">
                    {a.name} <span className="text-slate-500">{bytesLabel(a.content_b64.length * 0.75)}</span>
                    <button type="button" className="text-slate-400 hover:text-white" onClick={() => setAttachments((prev) => prev.filter((x) => x.name !== a.name))}>×</button>
                  </span>
                ))}
              </div>
            )}
            <div className="flex flex-wrap justify-end gap-2">
              <Button type="button" onClick={() => setCreating(false)}>Отмена</Button>
              <Button type="submit" variant="primary" loading={busy === "create"} disabled={profiles.length === 0}>Создать и запустить</Button>
            </div>
          </form>
        </Card>
      )}

      {loaded && (
        <div className="grid items-start gap-5 xl:grid-cols-[20rem_minmax(0,1fr)]">
          <Card className="min-w-0 overflow-hidden">
            <div className="border-b border-white/5 px-4 py-3 text-sm font-semibold text-white">Задачи</div>
            {sessions.length === 0 ? (
              <div className="px-4 py-8 text-center text-xs text-slate-400">Пока нет CTF-сессий. Нажмите «Новая задача».</div>
            ) : (
              <div className="max-h-[36rem] divide-y divide-white/5 overflow-y-auto">
                {sessions.map((s) => (
                  <button
                    key={s.id}
                    type="button"
                    onClick={() => setSelectedId(s.id)}
                    className={clsx("flex w-full flex-col gap-1 px-4 py-3 text-left transition hover:bg-white/[0.04]", selectedId === s.id && "bg-white/[0.06]")}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="truncate text-sm text-white">{s.challenge_name}</span>
                      <Badge tone={STATUS_TONE[s.status]}>{STATUS_LABEL[s.status]}</Badge>
                    </div>
                    <span className="truncate text-[11px] text-slate-400">{s.category} · {s.runner_name ?? "локальный сервер"} · {relativeTime(s.updated_at)}</span>
                  </button>
                ))}
              </div>
            )}
          </Card>

          <div className="min-w-0 space-y-5">
            {session === null && selectedId !== null && <div className="flex justify-center py-12"><Spinner className="h-5 w-5" /></div>}
            {session === null && selectedId === null && (
              <EmptyState title="Выберите задачу или создайте новую" text="EnIGMA попробует решить CTF-задание автономно: будет писать команды, выполнять их в песочнице и сообщит флаг через submit." />
            )}
            {session && (
              <>
                <Card className="space-y-4 p-5">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <h2 className="truncate text-lg font-semibold text-white">{session.challenge_name}</h2>
                      <p className="text-xs text-slate-400">
                        {session.category} · {session.llm_profile_name ?? "профиль удалён"}{session.llm_model ? ` / ${session.llm_model}` : ""} · {" "}
                        {session.runner_name ?? "локальный сервер панели"} · ходов: {session.turns}/{session.max_turns}
                      </p>
                    </div>
                    <Badge tone={STATUS_TONE[session.status]}>{STATUS_LABEL[session.status]}</Badge>
                  </div>
                  {session.flag && (
                    <div className="rounded-xl border border-signal-ok/30 bg-signal-ok/10 px-4 py-3">
                      <p className="text-[11px] uppercase tracking-wide text-slate-400">Найден флаг</p>
                      <p className="break-all font-mono text-sm text-white">{session.flag}</p>
                    </div>
                  )}
                  {session.error && <ErrorNote message={session.error} />}
                  {session.attachments.length > 0 && (
                    <p className="text-xs text-slate-400">Файлы задания: <span className="font-mono">{session.attachments.join(", ")}</span></p>
                  )}
                  <div className="flex flex-wrap gap-2">
                    {session.status === "running" ? (
                      <Button loading={busy === "stop"} onClick={() => act("stop", () => stopEnigmaSession(session.id))}>Остановить</Button>
                    ) : (
                      <Button
                        variant="primary"
                        loading={busy === "start"}
                        onClick={() => act("start", async () => {
                          const out = await startEnigmaSession(session.id);
                          setEvents([]);
                          lastSeq.current = -1;
                          return out;
                        })}
                      >
                        {session.status === "idle" ? "Запустить" : "Запустить снова"}
                      </Button>
                    )}
                    <Button
                      variant="danger"
                      disabled={session.status === "running"}
                      onClick={() => void confirm("Удалить эту CTF-сессию и её историю?").then((ok) => void (ok && act("delete", async () => {
                        await deleteEnigmaSession(session.id);
                        setSession(null);
                        setSelectedId(null);
                        setEvents([]);
                      })))}
                    >
                      Удалить
                    </Button>
                  </div>
                </Card>

                <Card className="min-w-0 overflow-hidden">
                  <div className="flex items-center justify-between border-b border-white/5 px-5 py-3">
                    <h2 className="text-sm font-semibold text-white">Ход решения</h2>
                    {session.status === "running" && <Spinner className="h-3.5 w-3.5" />}
                  </div>
                  <div ref={eventsBox} className="max-h-[44rem] space-y-3 overflow-y-auto px-5 py-4">
                    {events.length === 0 && <p className="text-xs text-slate-400">Событий пока нет.</p>}
                    {events.map((event) => <EventRow key={event.seq} event={event} />)}
                  </div>
                </Card>
              </>
            )}
          </div>
        </div>
      )}
    </>
  );
}

function EventRow({ event }: { event: EnigmaEvent }) {
  const p = event.payload as Record<string, unknown>;
  const text = typeof p.text === "string" ? p.text : "";
  const message = typeof p.message === "string" ? p.message : "";
  if (event.kind === "thought") {
    return (
      <div className="text-xs leading-relaxed text-slate-300">
        <span className="mr-2 text-[10px] uppercase tracking-wide text-slate-500">мысль</span>
        <span className="whitespace-pre-wrap">{text}</span>
      </div>
    );
  }
  if (event.kind === "action") {
    const command = typeof p.command === "string" ? p.command : text;
    return (
      <div className="rounded-lg border border-white/10 bg-black/30 px-3 py-2 font-mono text-xs leading-relaxed text-emerald-200 [overflow-wrap:anywhere]">
        <span className="select-none text-slate-500">$ </span>{command}
      </div>
    );
  }
  if (event.kind === "output") {
    return (
      <pre className="max-h-72 overflow-auto whitespace-pre-wrap rounded-lg border border-white/5 bg-white/[0.03] px-3 py-2 font-mono text-[11px] leading-relaxed text-slate-300 [overflow-wrap:anywhere]">{text}</pre>
    );
  }
  if (event.kind === "flag") {
    return (
      <div className="rounded-lg border border-signal-ok/30 bg-signal-ok/10 px-3 py-2 font-mono text-xs text-white [overflow-wrap:anywhere]">
        Флаг: {String(p.flag ?? "")}
      </div>
    );
  }
  if (event.kind === "error") {
    return <div className="rounded-lg border border-signal-bad/25 bg-signal-bad/10 px-3 py-2 text-xs text-signal-bad [overflow-wrap:anywhere]">{message || text}</div>;
  }
  if (event.kind === "status" || event.kind === "done") {
    return <div className="text-[11px] text-slate-500">{message || text || (event.kind === "done" ? `Завершено: ${String(p.status ?? "")}` : "")}</div>;
  }
  if (event.kind === "log") {
    return <pre className="whitespace-pre-wrap font-mono text-[11px] text-slate-500 [overflow-wrap:anywhere]">{text}</pre>;
  }
  return null;
}
