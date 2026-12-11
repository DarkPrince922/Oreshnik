import { useEffect, useState } from "react";

import { applyTheme, isThemeStorageEvent, loadTheme, saveTheme, type Theme } from "../lib/theme";

export default function ThemeToggle() {
  const [theme, setTheme] = useState<Theme>(() => document.documentElement.dataset.theme === "dark" ? "dark" : "light");
  const dark = theme === "dark";

  useEffect(() => {
    const sync = (event: StorageEvent) => {
      if (!isThemeStorageEvent(event)) return;
      const next = loadTheme();
      applyTheme(next);
      setTheme(next);
    };
    window.addEventListener("storage", sync);
    return () => window.removeEventListener("storage", sync);
  }, []);

  return (
    <button type="button" className="theme-toggle" role="switch" aria-checked={dark} aria-label="Тёмная тема"
      onClick={() => {
        const next = dark ? "light" : "dark";
        saveTheme(next);
        setTheme(next);
      }}>
      <span>Тёмная</span>
      <span className="theme-switch" aria-hidden="true" />
    </button>
  );
}
