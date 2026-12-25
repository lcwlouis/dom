// A view preference remembered in this browser. Private windows may refuse storage: a read then finds nothing, and a
// write is dropped, so the choice still holds for this visit.
export function readStored(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

export function writeStored(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // refused: see above
  }
}
