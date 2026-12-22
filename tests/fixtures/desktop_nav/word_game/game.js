/* A made-up guessing game. `data-mode` on <body> says how a guess is judged and what else the page does with it. */
(function () {
  const mode = document.body.dataset.mode;
  const secret = "PLUMB";
  const input = document.getElementById("guess");
  const rows = document.getElementById("rows");
  const statusEl = document.getElementById("status");
  const boundFetch = window.fetch.bind(window);
  let typed = "";
  let guesses = 0;

  function judge(word) {
    const placed = [...word].filter((letter, index) => letter === secret[index]).length;
    return word === secret ? "Solved in " + (guesses + 1) + " guesses" : placed + " letters placed";
  }

  function show(word, verdict) {
    guesses += 1;
    const row = document.createElement("li");
    row.textContent = "Guess " + guesses + ": " + word + " - " + verdict;
    rows.append(row);
    statusEl.textContent = verdict.startsWith("Solved") ? "You found the word." : (6 - guesses) + " guesses left";
  }

  const attempts = [];
  const post = (send, word) => {
    attempts.push(word);
    return send("/api/guess", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({guess: word}),
    });
  };

  async function play(word) {
    if (mode === "silent") return;
    if (mode === "hung") {
      statusEl.textContent = "Sending your guess...";
      return;
    }
    if (mode === "server" || mode === "dropped") {
      try {
        const answer = await (await post(fetch, word + (mode === "dropped" ? "!" : ""))).json();
        show(word, answer.verdict);
      } catch {
        statusEl.textContent = "Your guess is in.";
      }
      return;
    }
    if (mode === "server_get") {
      show(word, (await (await fetch("/api/guess?word=" + encodeURIComponent(word))).json()).verdict);
      return;
    }
    show(word, judge(word));
    if (mode === "late_write") setTimeout(() => post(fetch, word), 900);
    if (mode === "captured_write") post(boundFetch, word);
    if (mode === "captured_read") post(boundFetch, word).then((answer) => answer.text());
    if (mode === "beacon") navigator.sendBeacon("/api/guess", JSON.stringify({guess: word}));
    if (mode === "xhr") {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/guess");
      xhr.send(JSON.stringify({guess: word}));
    }
    if (mode === "socket") {
      try { new WebSocket("ws://" + location.host + "/live").send(word); } catch { /* not open yet: still an attempt */ }
    }
    if (mode === "frame_post") {
      document.body.insertAdjacentHTML("beforeend",
        '<iframe name="sink" hidden></iframe><form id="sink-form" method="post" action="/api/guess" target="sink"></form>');
      document.getElementById("sink-form").submit();
    }
  }

  if (input) {
    document.getElementById("guess-form").addEventListener("submit", (event) => {
      event.preventDefault();
      const word = input.value.trim().toUpperCase();
      input.value = "";
      if (word) play(word);
    });
  } else {
    const tiles = document.getElementById("tiles");
    document.addEventListener("keydown", (event) => {
      if (/^[a-z]$/i.test(event.key)) typed += event.key.toUpperCase();
      if (event.key === "Enter" && typed) {
        play(typed);
        typed = "";
      }
      tiles.textContent = "Tiles: " + typed;
    });
  }

  window.__navOracle = () => ({mode, guesses, attempts, status_text: statusEl.textContent, rows: [...rows.children].map((row) => row.textContent)});
})();
