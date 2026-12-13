import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";

import { api, errorMessage } from "../lib/api";
import { Button, Card, ErrorNote, Field } from "./ui";

type Account = { configured: boolean; balance: number | null };
type Offer = { id: number; gpu: string; vram: number; hourly: number; location: string | null };
type Deployment = {
  id: string;
  instance_id: number | null;
  model: string;
  hourly: number;
  status: "renting" | "installing" | "ready" | "failed" | "unconfirmed" | "destroyed";
  detail: string;
  profile_id: number | null;
};

const statuses: Record<Deployment["status"], string> = {
  renting: "Подтверждение аренды",
  installing: "Установка",
  ready: "Готово",
  failed: "Ошибка",
  unconfirmed: "Аренда не подтверждена",
  destroyed: "Удалено",
};
const usd = new Intl.NumberFormat("ru", { style: "currency", currency: "USD", maximumFractionDigits: 4 });

export default function VastLlmSettings() {
  const [account, setAccount] = useState<Account | null>(null);
  const [key, setKey] = useState("");
  const [filters, setFilters] = useState({ gpu: "RTX PRO 6000", vram: "96", minimum: "1", maximum: "1.5", disk: "125" });
  const [offers, setOffers] = useState<Offer[] | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [url, setUrl] = useState("");
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [requestId, setRequestId] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const refresh = async () => {
      try {
        const { data } = await api.get<Deployment[]>("/api/vast/deployments", { signal: controller.signal });
        if (active) setDeployments(data);
      } catch (e) {
        if (active) setError(errorMessage(e));
      }
    };
    void api.get<Account>("/api/vast/account", { signal: controller.signal })
      .then(({ data }) => { if (active) setAccount(data); })
      .catch((e) => { if (active) setError(errorMessage(e)); });
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 6000);
    return () => {
      active = false;
      controller.abort();
      window.clearInterval(timer);
    };
  }, []);

  const run = async (action: string, operation: () => Promise<void>) => {
    setBusy(action);
    setError(null);
    try {
      await operation();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  };

  const criteria = {
    gpu: filters.gpu,
    vram: Number(filters.vram),
    minimum: Number(filters.minimum),
    maximum: Number(filters.maximum),
    disk: Number(filters.disk),
  };
  const offer = offers?.find((row) => row.id === selected);
  const replace = (row: Deployment) => {
    setDeployments((current) => [row, ...current.filter((item) => item.id !== row.id)]);
  };
  const updateFilter = (name: keyof typeof filters, value: string) => {
    setFilters((current) => ({ ...current, [name]: value }));
    setOffers(null);
    setSelected(null);
    setRequestId(null);
  };

  const saveKey = (event: FormEvent) => {
    event.preventDefault();
    void run("key", async () => {
      const { data } = await api.put<Account>("/api/vast/account", { api_key: key });
      setKey("");
      setAccount(data);
      setOffers(null);
      setSelected(null);
      setRequestId(null);
    });
  };

  const search = (event: FormEvent) => {
    event.preventDefault();
    void run("search", async () => {
      const { data } = await api.post<Offer[]>("/api/vast/offers", criteria, { timeout: 35000 });
      setOffers(data);
      setSelected(null);
      setRequestId(null);
    });
  };

  const rent = (event: FormEvent) => {
    event.preventDefault();
    if (!offer || !window.confirm(`Арендовать ${offer.gpu} за ${usd.format(offer.hourly)}/ч и установить GGUF? Vast.ai будет начислять плату за аренду.`)) return;
    void run("rent", async () => {
      const id = requestId ?? requestUuid();
      setRequestId(id);
      const { data } = await api.post<Deployment>("/api/vast/deployments", {
        ...criteria, maximum: offer.hourly, request_id: id, offer_id: offer.id, gguf_url: url.trim(),
      }, { timeout: 55000 });
      replace(data);
      setSelected(null);
      setOffers(null);
      setRequestId(null);
    });
  };

  const destroy = (row: Deployment) => {
    if (!window.confirm("Удалить инстанс Vast.ai и профиль? Данные на инстансе будут удалены.")) return;
    void run(row.id, async () => {
      const { data } = await api.delete<Deployment>(`/api/vast/deployments/${row.id}`, { timeout: 45000 });
      replace(data);
    });
  };

  return (
    <Card className="mb-6 space-y-5 p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-sm font-semibold text-white">Vast.ai и GGUF для Codex</h2>
        {account?.configured && account.balance !== null && (
          <button type="button" className="text-sm text-accent-soft" title="Обновить баланс" disabled={busy !== null}
            onClick={() => void run("balance", async () => setAccount((await api.get<Account>("/api/vast/account")).data))}>
            Баланс {usd.format(account.balance)} ↻
          </button>
        )}
      </div>
      <ErrorNote message={error} />
      <form className="flex flex-wrap items-end gap-3" onSubmit={saveKey}>
        <div className="min-w-52 flex-1">
          <Field label="API-ключ Vast.ai">
            <input className="field" type="password" autoComplete="off" required maxLength={500}
              value={key} placeholder={account?.configured ? "Ключ сохранён" : "Введите ключ"}
              onChange={(event) => setKey(event.target.value)} />
          </Field>
        </div>
        <Button type="submit" loading={busy === "key"} disabled={busy !== null}>Сохранить ключ</Button>
      </form>
      {account?.configured && (
        <>
          <form onSubmit={search} className="space-y-3">
            <div className="grid gap-3 md:grid-cols-[2fr_repeat(4,1fr)]">
              <Field label="Видеокарта">
                <input className="field" value={filters.gpu} maxLength={80}
                  onChange={(event) => updateFilter("gpu", event.target.value)} />
              </Field>
              {([
                ["vram", "Мин. VRAM, ГБ", 0, 512, 1],
                ["minimum", "От, $/ч", 0, 100, 0.0001],
                ["maximum", "До, $/ч", 0.0001, 100, 0.0001],
                ["disk", "Диск, ГБ", 20, 1000, 1],
              ] as const).map(([field, label, min, max, step]) => (
                <Field key={field} label={label}>
                  <input className="field" type="number" value={filters[field]} min={min} max={max} step={step} required
                    onChange={(event) => updateFilter(field, event.target.value)} />
                </Field>
              ))}
            </div>
            <Button type="submit" loading={busy === "search"} disabled={busy !== null}>Найти предложения</Button>
          </form>
          {offers?.length === 0 && <p className="text-sm text-slate-400">Предложений с этими параметрами нет.</p>}
          {!!offers?.length && (
            <form className="space-y-3" onSubmit={rent}>
              <Field label="Предложение Vast.ai">
                <select className="field" required value={selected ?? ""}
                  onChange={(event) => { setSelected(Number(event.target.value) || null); setRequestId(null); }}>
                  <option value="">Выберите инстанс</option>
                  {offers.map((row) => (
                    <option key={row.id} value={row.id}>
                      #{row.id} · {row.gpu} · {Math.round(row.vram)} ГБ · {usd.format(row.hourly)}/ч{row.location ? ` · ${row.location}` : ""}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Ссылка на GGUF в Hugging Face" hint="Откройте страницу нужного файла .gguf и скопируйте ссылку.">
                <input className="field" type="url" required maxLength={1000} value={url}
                  placeholder="https://huggingface.co/…/blob/main/…gguf"
                  onChange={(event) => { setUrl(event.target.value); setRequestId(null); }} />
              </Field>
              <Button type="submit" variant="primary" loading={busy === "rent"} disabled={busy !== null || !offer}>
                Арендовать и установить
              </Button>
            </form>
          )}
        </>
      )}
      {deployments.length > 0 && (
        <ul className="space-y-3" aria-live="polite">
          {deployments.map((row) => (
            <li key={row.id} className="flex flex-wrap items-center justify-between gap-3 border-t border-white/10 pt-3">
              <div className="min-w-0 text-sm">
                <p className="break-all text-slate-100">{row.model} · {statuses[row.status]}</p>
                <p className="text-xs text-slate-400">
                  {row.instance_id ? `Vast.ai #${row.instance_id} · ` : ""}{usd.format(row.hourly)}/ч
                  {row.detail ? ` · ${row.detail}` : ""}
                </p>
                {row.status === "ready" && row.profile_id && (
                  <Link className="text-xs text-accent-soft" to="/llm">Открыть LLM-профили</Link>
                )}
              </div>
              {row.status !== "destroyed" && row.status !== "renting" && (row.instance_id || row.status === "unconfirmed") && (
                <Button variant="danger" loading={busy === row.id} disabled={busy !== null} onClick={() => destroy(row)}>
                  Удалить аренду
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function requestUuid(): string {
  // getRandomValues also works when the panel is served over HTTP on a private host.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
