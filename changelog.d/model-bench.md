- **Model bench.** `dom bench quick` tells you, in about 8 to 19 minutes, whether another home chat model can stand
  in for the current one, and `dom bench full` adds a blind voice judge, the desktop course and the between-chats
  simulator. Results stay outside the repo; only the judge on your Anthropic key costs anything (capped at $1). A
  check the current home model fails every time is listed first as a known gap, so it no longer blocks a comparison;
  a candidate that fails it another way still does.
- **No false "takes no photos" after a model swap.** A home model that is briefly not served no longer gets marked
  as text-only for 30 minutes; the photo check simply tries again later.
