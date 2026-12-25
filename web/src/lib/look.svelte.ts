import { getContext, setContext } from "svelte";
import { readStored, writeStored } from "./storage";

/** "new" is the redesign's look; "classic" is the dashboard as it was. A view preference like the theme (theme.svelte.ts),
 * remembered in this browser. Classic is an explicit opt-out. It holds no private data. */
export type Look = "new" | "classic";
const KEY = "dom-look";

const stored = (): Look => (readStored(KEY) === "classic" ? "classic" : "new");

class LookState {
  value = $state<Look>(stored());

  get on() {
    return this.value === "new";
  }

  set(value: Look) {
    this.value = value;
    writeStored(KEY, value);
  }
}

export const look = new LookState();

// App provides the dashboard theme. LookScope can also opt a subtree into it (e.g. in the gallery).
// Portals render outside their parent, so they read its scope here and carry the attribute themselves.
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
