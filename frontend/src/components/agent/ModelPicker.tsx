import clsx from "clsx";
import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from "react";

import { errorMessage, type LLMProfile } from "../../lib/api";
import { encodeChoice, profileModels, type Choice } from "../../lib/modelChoice";
import { Button, Spinner } from "../ui";
import { CheckIcon, SearchIcon } from "./icons";

const PAGE_SIZE = 80;

export default function ModelPicker({
  profiles, profileId, profileName, model, disabled, saving, onSelect,
}: {
  profiles: LLMProfile[];
  profileId: number | null;
  profileName: string | null;
  model: string | null;
  disabled: boolean;
  saving: boolean;
  onSelect: (choice: Choice) => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(-1);
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [error, setError] = useState<string | null>(null);
  const anchor = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const listId = useId();
  const optionId = (index: number) => `${listId}-${index}`;
  const choices = useMemo(() => {
    if (!open) return [];
    const words = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const ordered = [...profiles].sort((a, b) => Number(b.id === profileId) - Number(a.id === profileId));
    return ordered.flatMap((profile) => {
      const models = profileModels(profile);
      if (profile.id === profileId) {
        models.sort((a, b) => Number(b === model) - Number(a === model));
      }
      const group = profile.name;
      const keywords = `${group} ${profile.codex_only ? "Vast.ai" : profile.provider}`.toLowerCase();
      return models
        .filter((name) => {
          const label = `${keywords} ${name.toLowerCase()}`;
          return words.every((word) => label.includes(word));
        })
        .map((name) => ({ profileId: profile.id, model: name, group }));
    });
  }, [open, profiles, profileId, model, query]);
  const visible = choices.slice(0, limit);
  const highlighted = active < visible.length ? visible[active] : undefined;

  const close = (restoreFocus = false) => {
    setOpen(false);
    if (restoreFocus) requestAnimationFrame(() => trigger.current?.focus());
  };

  useEffect(() => {
    if (open) input.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!saving && event.target instanceof Node && !anchor.current?.contains(event.target)) setOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open, saving]);

  const choose = async (choice: Choice) => {
    if (saving || disabled) return;
    if (choice.profileId === profileId && choice.model === model) {
      close(true);
      return;
    }
    setError(null);
    try {
      await onSelect(choice);
      close(true);
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  const navigate = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Enter") {
      event.preventDefault();
      const choice = highlighted ?? visible[0];
      if (choice) void choose(choice);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (saving || visible.length === 0) return;
      const next = event.key === "ArrowDown"
        ? Math.min(active + 1, choices.length - 1)
        : Math.max(active < 0 ? 0 : active - 1, 0);
      if (next >= limit) setLimit(limit + PAGE_SIZE);
      setActive(next);
      requestAnimationFrame(() => document.getElementById(optionId(next))?.scrollIntoView({ block: "nearest" }));
    }
  };

  return (
    <div ref={anchor} className="relative min-w-0 max-w-full" onKeyDown={(event) => {
      if (open && event.key === "Escape" && !saving) {
        event.preventDefault();
        event.stopPropagation();
        close(true);
      }
    }} onBlur={(event) => {
      if (open && !saving && event.relatedTarget instanceof Node && !anchor.current?.contains(event.relatedTarget)) close();
    }}>
      <Button type="button" className="max-w-full !px-2 !py-1 !text-xs" aria-label="Сменить модель"
        disabled={disabled || saving} aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listId : undefined}
        onClick={(event) => {
          trigger.current = event.currentTarget;
          if (open) close();
          else {
            setQuery("");
            setActive(-1);
            setLimit(PAGE_SIZE);
            setError(null);
            setOpen(true);
          }
        }}>
        <span className="truncate">{[profileName, model].filter(Boolean).join(" · ") || "Выбрать модель"}</span>
        <span aria-hidden="true">▾</span>
      </Button>
      {open && (
        <div className="absolute bottom-full left-0 z-30 mb-2 w-[min(23rem,calc(100vw-5rem))] overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--surface)] shadow-lg">
          <div className="flex items-center gap-2 border-b border-[var(--border)] px-3 py-2 text-slate-400">
            <SearchIcon className="h-4 w-4 shrink-0" />
            <input ref={input} role="combobox" aria-label="Поиск модели или профиля" aria-autocomplete="list"
              aria-expanded="true" aria-controls={listId} aria-activedescendant={highlighted ? optionId(active) : undefined}
              value={query} readOnly={saving} placeholder="Модель или профиль" className="min-w-0 flex-1 bg-transparent text-sm outline-none"
              onKeyDown={navigate} onChange={(event) => {
                setQuery(event.target.value);
                setActive(-1);
                setLimit(PAGE_SIZE);
                document.getElementById(listId)?.scrollTo({ top: 0 });
              }} />
            {saving && <Spinner />}
          </div>
          <div id={listId} role="listbox" aria-label="Доступные модели" aria-busy={saving}
            className="max-h-[min(16rem,34vh)] overflow-y-auto overscroll-contain px-1.5 py-1">
            {visible.map((choice, index) => {
              const selected = choice.profileId === profileId && choice.model === model;
              return (
                <div key={encodeChoice(choice)} role="presentation">
                  {(index === 0 || visible[index - 1].profileId !== choice.profileId) && (
                    <div className="truncate px-2 pb-0.5 pt-1.5 text-[11px] font-semibold text-slate-500" aria-hidden="true">{choice.group}</div>
                  )}
                  <button type="button" id={optionId(index)} role="option" aria-selected={selected}
                    aria-label={`${choice.group} · ${choice.model}`} tabIndex={-1} disabled={disabled || saving}
                    title={choice.model} onMouseDown={(event) => event.preventDefault()} onClick={() => void choose(choice)}
                    className={clsx("flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-accent/[0.08]", active === index && "bg-[var(--tint)]")}>
                    <span className="min-w-0 flex-1 truncate">{choice.model}</span>
                    {selected && <CheckIcon className="h-3.5 w-3.5 shrink-0 text-accent-soft" />}
                  </button>
                </div>
              );
            })}
          </div>
          {visible.length === 0 && (
            <p className="px-3 pb-3 text-xs text-slate-500" role="status">
              {profiles.length ? "Модели не найдены." : "Нет профилей с поддержкой Responses API."}
            </p>
          )}
          {visible.length < choices.length && (
            <button type="button" className="w-full border-t border-[var(--border)] px-3 py-2 text-left text-xs text-accent-soft"
              disabled={saving} onClick={() => { setLimit(limit + PAGE_SIZE); input.current?.focus(); }}>
              Показать ещё · {visible.length} из {choices.length}
            </button>
          )}
          {error && <p className="border-t border-[var(--border)] px-3 py-2 text-xs text-signal-bad" role="alert">{error}</p>}
        </div>
      )}
    </div>
  );
}
