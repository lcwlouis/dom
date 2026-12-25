import { readStored, writeStored } from "./storage";

export type Theme = "dark" | "light";
const KEY = "dom-theme";

function stored(): Theme | null {
  const value = readStored(KEY);
  return value === "dark" || value === "light" ? value : null;
}

function system(): Theme {
  return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}

/** Dark or light, remembered in this browser; the system preference until the owner picks one. */
class ThemeState {
  value = $state<Theme>(stored() ?? system());

  apply() {
    document.documentElement.dataset.theme = this.value;
  }

  toggle() {
    this.value = this.value === "dark" ? "light" : "dark";
    writeStored(KEY, this.value);
    this.apply();
  }
}

export const theme = new ThemeState();
