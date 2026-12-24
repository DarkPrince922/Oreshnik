import { useEffect, useState, type FormEvent } from "react";

import { Button, ErrorNote, Field, Modal } from "../ui";
import { createRunner, errorMessage, updateRunner, type Runner, type RunnerKind } from "../../lib/api";
import { useAuth } from "../../lib/auth";
import { hasLogin } from "../../lib/hostKey";
import { MAX_SCANS_PER_USER_CAP, MAX_TARGETS_CAP, defaultTargetsField, parseLimit } from "../../lib/runnerLimits";

interface Form {
  name: string;
  kind: RunnerKind;
  ssh_host: string;
  ssh_port: string;
  ssh_user: string;
  ssh_private_key: string;
  ssh_password: string;
  clear_key: boolean;
  clear_password: boolean;
  max_scans_per_user: string;
  max_targets: string;
  /** Once the user has typed in the targets field, switching the kind no longer rewrites it. */
  targets_touched: boolean;
}
const emptyForm: Form = {
  name: "", kind: "mock", ssh_host: "", ssh_port: "22", ssh_user: "", ssh_private_key: "", ssh_password: "",
  clear_key: false, clear_password: false, max_scans_per_user: "", max_targets: "", targets_touched: false,
};

export default function RunnerFormModal({
  open,
  editing,
  defaultKind = "mock",
  onClose,
  onSaved,
}: {
  open: boolean;
  editing: Runner | null;
  defaultKind?: RunnerKind;
  onClose: () => void;
  onSaved: (r: Runner) => void;
}) {
  const { user } = useAuth();
  const canLocal = user?.role === "admin" || user?.local_runner_access === true;
  const [form, setForm] = useState<Form>(emptyForm);
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setBusy(false);
    setFormError(null);
    if (editing) {
      setForm({
        ...emptyForm,
        name: editing.name,
        kind: editing.kind,
        ssh_host: editing.ssh_host ?? "",
        ssh_port: String(editing.ssh_port ?? 22),
        ssh_user: editing.ssh_user ?? "",
        max_scans_per_user: editing.max_scans_per_user === null ? "" : String(editing.max_scans_per_user),
        max_targets: editing.max_targets === null ? "" : String(editing.max_targets),
        targets_touched: true,
      });
    } else {
      const kind = defaultKind === "local" && !canLocal ? "ssh" : defaultKind;
      setForm({ ...emptyForm, kind, max_targets: defaultTargetsField(kind) });
    }
  }, [open, editing, defaultKind, canLocal]);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setFormError(null);
    const ssh = form.kind === "ssh";
    if (ssh && !hasLogin({
      key: form.ssh_private_key, password: form.ssh_password,
      hadKey: !!editing?.has_ssh_key, hadPassword: !!editing?.has_ssh_password,
      clearKey: form.clear_key, clearPassword: form.clear_password,
    })) {
      setFormError("Нужен хотя бы один способ входа: приватный ключ или пароль.");
      return;
    }
    const perUser = parseLimit(form.max_scans_per_user, MAX_SCANS_PER_USER_CAP, "Сканов на аккаунт");
    const targets = parseLimit(form.max_targets, MAX_TARGETS_CAP, "Целей одновременно");
    if (!perUser.ok || !targets.ok) {
      setFormError(!perUser.ok ? perUser.error : !targets.ok ? targets.error : null);
      return;
    }
    const limits = { max_scans_per_user: perUser.value, max_targets: targets.value };
    setBusy(true);
    try {
      const port = Number(form.ssh_port) || 22;
      const credentials = {
        ...(form.ssh_private_key.trim() ? { ssh_private_key: form.ssh_private_key } : {}),
        ...(form.ssh_password ? { ssh_password: form.ssh_password } : {}),
      };
      const saved = editing
        ? await updateRunner(editing.id, {
            name: form.name,
            ...limits,
            ...(ssh
              ? { ssh_host: form.ssh_host, ssh_port: port, ssh_user: form.ssh_user, ...credentials, clear_ssh_key: form.clear_key, clear_ssh_password: form.clear_password }
              : {}),
          })
        : await createRunner({
            name: form.name,
            kind: form.kind,
            ...limits,
            ...(ssh ? { ssh_host: form.ssh_host, ssh_port: port, ssh_user: form.ssh_user, ...credentials } : {}),
          });
      onSaved(saved);
    } catch (err) {
      setFormError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title={editing ? "Изменить раннер" : "Новый раннер"}>
      <form onSubmit={submit} className="space-y-4">
        <Field label="Название">
          <input className="field" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required maxLength={100} placeholder="build-server-1" />
        </Field>

        {!editing && (
          <Field label="Тип" hint={{ mock: "Симуляция: токены не тратятся — для отладки панели.", local: "Strix + Docker на сервере панели.", ssh: "Удалённый хост. Панель подключится по SSH (ключом или паролем), попросит сверить отпечаток хоста и сможет установить Docker, Strix, EnIGMA и «Код»." }[form.kind]}>
            <select
              className="field"
              value={form.kind}
              onChange={(e) => {
                const kind = e.target.value as RunnerKind;
                setForm({ ...form, kind, ...(form.targets_touched ? {} : { max_targets: defaultTargetsField(kind) }) });
              }}
            >
              <option value="mock">Mock (симуляция)</option>
              {canLocal && <option value="local">Локальный (Strix + Docker)</option>}
              <option value="ssh">SSH-хост</option>
            </select>
          </Field>
        )}

        {form.kind === "ssh" && (
          <>
            <div className="grid grid-cols-3 gap-3">
              <div className="col-span-2">
                <Field label="Хост" hint={editing ? "Если изменить адрес или порт, подтверждённый ключ хоста сбросится." : undefined}>
                  <input className="field font-mono" value={form.ssh_host} onChange={(e) => setForm({ ...form, ssh_host: e.target.value })} required placeholder="10.0.0.5" />
                </Field>
              </div>
              <Field label="Порт">
                <input className="field font-mono" type="number" min={1} max={65535} value={form.ssh_port} onChange={(e) => setForm({ ...form, ssh_port: e.target.value })} />
              </Field>
            </div>
            <Field label="Пользователь">
              <input className="field font-mono" value={form.ssh_user} onChange={(e) => setForm({ ...form, ssh_user: e.target.value })} required placeholder="root" />
            </Field>
            <Field label="Приватный ключ" hint={editing?.has_ssh_key ? "Ключ сохранён. Оставьте пустым, чтобы не менять." : "PEM / OpenSSH, без пароля; публичная часть — в authorized_keys пользователя. Хранится в зашифрованном виде. Нужен ключ или пароль."}>
              <textarea className="field h-24 resize-none font-mono text-xs" value={form.ssh_private_key} onChange={(e) => setForm({ ...form, ssh_private_key: e.target.value })} placeholder="-----BEGIN OPENSSH PRIVATE KEY-----" spellCheck={false} />
            </Field>
            <Field label="Пароль" hint={editing?.has_ssh_password ? "Пароль сохранён. Оставьте пустым, чтобы не менять." : "Вход по паролю менее надёжен, чем по ключу: пароль можно подобрать. Хранится в зашифрованном виде и отправляется только хосту с подтверждённым ключом. Если указаны оба, сначала пробуется ключ."}>
              <input className="field font-mono" type="password" autoComplete="new-password" value={form.ssh_password} onChange={(e) => setForm({ ...form, ssh_password: e.target.value })} placeholder={editing?.has_ssh_password ? "••••••••" : ""} aria-label="Пароль" />
            </Field>
            {editing && (editing.has_ssh_key || editing.has_ssh_password) && (
              <div className="space-y-1.5 text-xs text-slate-400">
                {editing.has_ssh_password && (
                  <label className="flex items-center gap-2"><input type="checkbox" className="accent-[#7c5cff]" checked={form.clear_password} onChange={(e) => setForm({ ...form, clear_password: e.target.checked })} /> Удалить сохранённый пароль</label>
                )}
                {editing.has_ssh_key && (
                  <label className="flex items-center gap-2"><input type="checkbox" className="accent-[#7c5cff]" checked={form.clear_key} onChange={(e) => setForm({ ...form, clear_key: e.target.checked })} /> Удалить сохранённый ключ</label>
                )}
                <p className="text-[11px] text-slate-600">Хотя бы один способ входа должен остаться. Для установки системных пакетов нужен root или sudo без пароля — пароль входа для sudo не используется.</p>
              </div>
            )}
          </>
        )}

        <div className="grid grid-cols-2 gap-3">
          <Field label="Сканов на аккаунт" hint="Сколько сканов одного пользователя может быть активно (в очереди или идёт) на этом раннере. Пусто — по умолчанию панели (обычно 3).">
            <input className="field font-mono" inputMode="numeric" value={form.max_scans_per_user} onChange={(e) => setForm({ ...form, max_scans_per_user: e.target.value })} placeholder="как в настройках" aria-label="Сканов на аккаунт" />
          </Field>
          <Field label="Целей одновременно" hint="Сколько разных доменов и хостов сканируется на раннере сразу. Пусто — без лимита.">
            <input className="field font-mono" inputMode="numeric" value={form.max_targets} onChange={(e) => setForm({ ...form, max_targets: e.target.value, targets_touched: true })} placeholder="без лимита" aria-label="Целей одновременно" />
          </Field>
        </div>

        <ErrorNote message={formError} />
        <div className="flex justify-end gap-2 pt-2">
          <Button type="button" onClick={onClose}>Отмена</Button>
          <Button type="submit" variant="primary" loading={busy}>{editing ? "Сохранить" : "Создать"}</Button>
        </div>
      </form>
    </Modal>
  );
}
