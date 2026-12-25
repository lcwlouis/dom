// The search mode the owner last picked (D19): "words" (keywords, the default) or "meaning" (the embedding index).
// Remembered in this browser, so the top box and the Search page start where the owner left them.
import { readStored, writeStored } from "./storage";

const KEY = "dom-search-mode";

const stored = () => readStored(KEY) === "meaning";

class SearchMode {
  meaning = $state(stored());

  set(meaning: boolean) {
    this.meaning = meaning;
    writeStored(KEY, meaning ? "meaning" : "words");
  }
}

export const searchMode = new SearchMode();
