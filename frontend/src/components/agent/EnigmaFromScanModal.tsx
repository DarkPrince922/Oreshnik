import { useEffect, useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";

import {
  createEnigmaFromScan,
  errorMessage,
  listEnigmaHosts,
  listProfiles,
  startEnigmaSession,
  type EnigmaCategory,
  type EnigmaHost,
  type LLMProfile,
} from "../../lib/api";
import { usableProfiles } from "../../lib/agentModel";
import { defaultChoice, modelToSend, type Choice } from "../../lib/modelChoice";
import ModelSelect from "../ModelSelect";
import { Button, ErrorNote, Field, Modal, Spinner } from "../ui";

const CATEGORIES: { value: EnigmaCategory; label: string }[] = [
  { value: "misc", label: "Misc" }, { value: "pwn", label: "Pwn" }, { value: "web", label: "Web" }, { value: "crypto", label: "Crypto" },
  { value: "rev", label: "Reverse" }, { value: "forensics", label: "Forensics" }, { value: "stego", label: "Stego" }, { value: "osint", label: "OSINT" },
];

/** «Передать в EnIGMA»: a new CTF session with the scan's report and findings attached, started right away. */
export default function EnigmaFromScanModal({ open, scanId, onClose }: { open: boolean; scanId: number; onClose: () => void }) {
  const navigate = useNavigate();
  const [profiles, setProfiles] = useState<LLMProfile[] | null>(null);
  const [hosts, setHosts] = useState<EnigmaHost[] | null>(null);
  const [choice, setChoice] = useState<Choice | null>(null);
  const [runnerId, setRunnerId] = useState("local");
  const [category, setCategory] = useState<EnigmaCategory>("web");
  const [maxTurns, setMaxTurns] = useState("40");
  const [flagFormat, setFlagFormat] = useState("flag{...}");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setRunnerId("local");
    setCategory("web");
    setMaxTurns("40");
    setFlagFormat("flag{...}");
    Promise.all([listProfiles(), listEnigmaHosts()])
      .then(([all, availableHosts]) => {
        const usable = usableProfiles(all);
        setProfiles(usable);
        setChoice(defaultChoice(usable));
        setHosts(availableHosts.filter((h) => h.kind === "local" || h.available));
      })
      .catch((e) => setError(errorMessage(e)));
  }, [open]);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (!choice || !profiles) return;
    setBusy(true);
    setError(null);
    try {
      const created = await createEnigmaFromScan(scanId, {
        llm_profile_id: choice.profileId,
        llm_model: modelToSend(profiles, choice),
        runner_id: runnerId === "local" ? null : Number(runnerId),
        category,
        max_turns: Number(maxTurns) || 40,
        flag_format: flagFormat.trim() || "flag{...}",
      });
      let notice: string | null = null;
      try {
        await startEnigmaSession(created.id);
      } catch (startError) {
        notice = errorMessage(startError);
      }
      onClose();
      navigate("/agent", { state: { sessionId: created.id, notice } });
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="Передать скан в EnIGMA">
      <form onSubmit={submit} className="space-y-4">
        <p className="text-sm leading-relaxed text-slate-400">
          Создадим CTF-сессию EnIGMA и приложим к ней отчёт скана <span className="font-mono text-slate-300">scan-report.md</span> и находки{" "}
          <span className="font-mono text-slate-300">findings.json</span>. Описание задания соберётся из цели, статуса и находок скана.
        </p>
        {(profiles === null || hosts === null) && !error && <Spinner />}
        {profiles && profiles.length === 0 && (
          <p className="text-sm text-signal-warn">Нужен профиль LLM с OpenAI, Grok или custom (Chat Completions API). Профили Claude EnIGMA не поддерживает.</p>
        )}
        {profiles && profiles.length > 0 && (
          <Field label="Модель">
            <ModelSelect profiles={profiles} value={choice} onChange={setChoice} required label="Модель" />
          </Field>
        )}
        {hosts && hosts.length > 0 && (
          <Field label="Где запускать">
            <select className="field" value={runnerId} onChange={(e) => setRunnerId(e.target.value)}>
              {hosts.map((h) => (
                <option key={h.id ?? "local"} value={h.id === null ? "local" : String(h.id)}>{h.name}</option>
              ))}
            </select>
          </Field>
        )}
        <div className="grid gap-4 sm:grid-cols-3">
          <Field label="Категория">
            <select className="field" value={category} onChange={(e) => setCategory(e.target.value as EnigmaCategory)}>
              {CATEGORIES.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
            </select>
          </Field>
          <Field label="Лимит ходов">
            <input className="field" type="number" min={1} max={200} value={maxTurns} onChange={(e) => setMaxTurns(e.target.value)} />
          </Field>
          <Field label="Формат флага">
            <input className="field font-mono" value={flagFormat} onChange={(e) => setFlagFormat(e.target.value)} />
          </Field>
        </div>
        <ErrorNote message={error} />
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Отмена</Button>
          <Button type="submit" variant="primary" loading={busy} disabled={!choice}>Создать и запустить</Button>
        </div>
      </form>
    </Modal>
  );
}
