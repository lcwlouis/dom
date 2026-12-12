import { getContext, setContext } from "svelte";

/** "new" is the redesign's look; "classic" is the dashboard as it was. A view preference like the theme (theme.svelte.ts),
 * remembered in this browser and off until the owner turns it on. It holds no private data. */
export type Look = "new" | "classic";
const KEY = "dom-look";

function stored(): Look {
  try {
    return localStorage.getItem(KEY) === "new" ? "new" : "classic";
  } catch {
    return "classic";
  }
}

class LookState {
  value = $state<Look>(stored());

  get on() {
    return this.value === "new";
  }

  set(value: Look) {
    this.value = value;
    try {
      localStorage.setItem(KEY, value);
    } catch {
      // Private windows may refuse storage; the look still switches for this visit.
    }
  }
}

export const look = new LookState();

// The switch alone styles nothing. A surface that has moved to the new look wraps itself in kit/LookScope.svelte, which
// puts data-look="new" on its own element while the switch is on and hands that scope down as context. Dialogs, sheets,
// menus and tooltips render through portals at the end of <body>, outside that element, so their content components
// read the scope here and carry the attribute themselves: a new-look page's dialog is new-look, an old page's stays old.
const SCOPE = Symbol("look-scope");

export function provideLookScope(scope: () => Look | undefined) {
  setContext(SCOPE, scope);
}

/** The look of the surface this component sits in: "new" inside an opted-in LookScope while the switch is on, otherwise
 * undefined, which renders no attribute at all. Call during component setup; read the returned getter in markup. */
export function useLookScope(): () => "new" | undefined {
  const scope = getContext<(() => Look | undefined) | undefined>(SCOPE);
  return () => (scope?.() === "new" ? "new" : undefined);
}
