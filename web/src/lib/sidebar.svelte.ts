import { readStored, writeStored } from "./storage";

const KEY = "dom-sidebar";

const stored = () => readStored(KEY) === "collapsed";

/** The desktop sidebar: full, or a slim rail of icons. Remembered in this browser. */
class SidebarState {
  collapsed = $state(stored());

  toggle() {
    this.collapsed = !this.collapsed;
    writeStored(KEY, this.collapsed ? "collapsed" : "expanded");
  }
}

export const sidebar = new SidebarState();

/** True when a key press belongs to whatever has focus: a text field, an editable area or a select. */
export function typing(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || target.closest("input, textarea, select, [contenteditable], [role='textbox'], [role='combobox']") !== null;
}
