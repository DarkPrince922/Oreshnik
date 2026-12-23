const THEME_KEY = "oreshnik-theme";

export type Theme = "light" | "dark";

export function loadTheme(): Theme {
  try {
    return localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light";
  } catch {
    return "light";
  }
}

export function applyTheme(theme: Theme): void {
  document.documentElement.dataset.theme = theme;
}

export function saveTheme(theme: Theme): void {
  applyTheme(theme);
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    // The theme can still change in the current page when browser storage is unavailable.
  }
}

export function isThemeStorageEvent(event: StorageEvent): boolean {
  return event.key === THEME_KEY || event.key === null;
}
