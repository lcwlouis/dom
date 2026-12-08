# Cross-chat agents: prior art (7 Dec 2026)

**Question:** has anyone built an AI that talks across several chats on its own, like a person, with shared context between them? Did it work?

**Short answer:** nobody has shipped exactly this, and the nearest attempts either wall the chats off or got burned on privacy. The closest real-world evidence is Muse, which mixed up information between users. Research gives us tools for the privacy problem but no finished solution.

Evidence quality: this was one web-search pass, mostly secondary sources. I opened no primary page in full. Items marked **[unverified]** came from a single secondary source or from search snippets.

## 1. Products

| What | What it does across chats | Verdict |
|---|---|---|
| **ChatGPT group chats** ([OpenAI](https://openai.com/blog/group-chats-in-chatgpt)) | Group chats are kept separate from private ones. Personal memory is not used in them, and no new memories are created from them. OpenAI says it is exploring finer controls. | Wall, not bridge. It is the safe default and the opposite of what Dom wants. |
| **Meta AI in WhatsApp** ([WABetaInfo on Side Chat](https://wabetainfo.com/whatsapp-is-testing-a-private-side-chat-feature-with-meta-ai/)) | When Meta AI is mentioned in a group, everyone sees the question and the answer. That interaction is not covered by Private Processing. Side Chat (private panel) was still in testing. | Public-in-group and private-aside are separate surfaces. Group memory handling **[unverified]**. |
| **Meta Muse** ([TechCrunch launch](https://techcrunch.com/2026/09/08/meta-debuts-its-muse-ai-agent-will-consumers-trust-it/)) | Proactive personal agent with long-term memory and a page per person in your life ([Cybernews](https://cybernews.com/ai-news/meta-muse-privacy/)). | Closest to Dom, and it went badly (section 3). |
| **OpenClaw** ([session docs](https://docs.openclaw.ai/concepts/session)) | One agent behind many channels. By default all DMs share one `main` session. Docs warn that Alice's private messages can become visible to Bob. The fix is `dmScope: per-channel-peer`, plus `identityLinks` to deliberately merge one person's identities. Docs also say one shared agent for mutually untrusted users is not a supported security boundary ([security docs](https://docs.openclaw.ai/security)). | Open-source cousin of Dom. It makes cross-chat sharing an explicit, opt-in link, not a default. |
| **ChatGPT Pulse** (OpenAI help center, "ChatGPT Pulse") | Proactive morning briefs built from memory. Retired in 2026 and folded into user-defined Scheduled Tasks ([Digit](https://www.digit.in/news/general/openai-is-retiring-chatgpt-pulse-and-replacing-it-with-scheduled-tasks-here-is-why.html)). | OpenAI's stated reason is reliability and manageability. A secondary source says engagement lagged **[unverified]**. Proactive features seem to survive when the user defines them. |
| **Character.AI group chat** ([TechCrunch](https://techcrunch.com/2023/10/11/character-ai-introduces-group-chats-where-people-and-multiple-ais-can-talk-to-each-other)) | Up to 5 characters and 5 humans in one room. Coverage called it rudimentary. | One shared room, not several chats. Little to learn on privacy. |
| **Pi** ([Borncity](https://borncity.com/news/inflection-ai-macht-chatbot-pi-zum-proaktiven-begleiter/)) | "Personalized check-ins" start conversations from past chats. Settings let you turn them on or off. | Single user, opt-in. Sentiment evidence thin **[unverified]**. |
| **Nomi** ([TechCrunch](https://techcrunch.com/2024/09/26/nomi-ai-wants-to-make-the-most-emotionally-intelligent-chatbots-on-the-market)) | Messages you after inactivity, using past chats as material. | Single user, no user-reaction evidence found. |
| **Friend.com** ([Tom's Guide](https://www.tomsguide.com/ai/i-wore-friend-the-ai-companion-that-listens-all-day-heres-what-surprised-me-most), [AppleInsider](https://appleinsider.com/articles/24/07/30/friend-is-the-creepy-and-dystopian-iphone-accessory-that-might-just-work)) | Always-listening pendant with check-ins. | Reviews split. Tom's Guide found well-timed check-ins made them feel noticed. AppleInsider called an unknowable detail (a friend's lunch) "fully creepy". |
| **Slack AI** ([The Register](https://www.theregister.com/2024/08/21/slack_ai_prompt_injection/)) | Searches across channels. | 2024 prompt-injection flaw leaked private-channel data. Patched. Public-channel behavior was called intended. |
| **Replika / Kindroid** | Replika's closest evidence is about unwanted sexual advances ([Vice](https://www.vice.com/en/article/my-ai-is-sexually-harassing-me-replika-chatbot-nudes/)), not check-ins. Kindroid proactive behavior: nothing found. | **Not verified.** |

I found no shipped Telegram or Discord bot that bridges chats on its own **[unverified; searched lightly]**.

## 2. Research

- **Generative Agents** ([Park et al.](https://arxiv.org/abs/2304.03442)): memory stream, reflection, planning. Information spread socially with no push: Isabella's party went from 1 agent (4%) to 13 (52%) in two days, and a mayoral candidacy from 4% to 32%. This is the right architecture for "carry things between people". It had no privacy model, since every agent was a cooperative NPC.
- **ConfAIde / "Can LLMs Keep a Secret?"** ([Mireshghallah et al.](https://arxiv.org/abs/2310.17884)): built on Nissenbaum's contextual integrity. GPT-4 and ChatGPT revealed private information in contexts where humans would not, 39% and 57% of the time (one secondary summary). The paper concludes that models are weak at reasoning about who may learn what.
- **PrivacyLens** ([Shao et al.](https://arxiv.org/abs/2409.00138)): models answer privacy questions well but leak in action. In an agent setup, GPT-4 and Llama-3-70B leaked in about 26% and 39% of cases, even when told to be careful. Simple prompting did little. Dom does the "action" version of this when he writes into another chat.
- **Mitigations:** [Microsoft PrivacyChecker](https://www.microsoft.com/en-us/research/?p=1155945) extracts each information flow and classifies whether it is appropriate before it goes out. [Lan et al.](https://arxiv.org/abs/2506.04245) train contextual-integrity reasoning with RL and cut inappropriate disclosure. [AgentSCOPE](https://arxiv.org/pdf/2603.04902) checks intermediate steps, not just the final output. I read abstracts only.
- **When to speak:**
  - [Inner Thoughts](https://arxiv.org/abs/2501.00383) (CHI 2025) has the agent form private thoughts and score its own motivation to say them. It beat a next-speaker-prediction baseline on all seven metrics. I did not read the full paper.
  - [Speak or Stay Silent](https://arxiv.org/abs/2603.11409) tested eight LLMs zero-shot and found a strong bias toward SPEAK. The authors say the skill must be explicitly trained, and fine-tuning gained up to 23 points of balanced accuracy. This is from the abstract and a secondary review.

## 3. What worked and what failed

**Failed or hurt:**
- **Muse.** Reuters, as relayed by [aiweekly](https://aiweekly.co/alerts/metas-muse-ai-leaked-bank-balances-across-accounts-reuters-says) and [CXOToday](https://cxotoday.com/cybersecurity/iski-baatein-uske-ghar-metas-muse-ai-agent-mixes-up-conversations/), reported staff flagging cross-account mix-ups and cryptic messages with other people's data. Meta called them "isolated incidents" and said the agent was hallucinating in response to built-in "engage between sessions" prompts. Reuters could not tell whether the data was real or invented. **[Reuters original not read.]** Either way, an agent pushed to speak without a real reason will invent a reason. Futurism also covers a user who quit after an eerie message, and Inc. columnist Jason Aten, who says he declined Messages access yet it was enabled (Inc., "Meta keeps apologizing for Muse", [TNW](https://thenextweb.com/news/meta-muse-private-messages-denial-jason-aten)). Meta denies it.
- **Slack AI:** cross-channel retrieval turned into a leak path.
- **OpenClaw defaults:** shared-session DMs. Its authors had to document the leak.

**Worked or looks promising:**
- Walls by default, with explicit linking (OpenAI group chats, OpenClaw `identityLinks`).
- Opt-in, user-defined proactivity (Pulse's replacement, Pi's settings).
- Check-ins that clearly reference something the user told the agent (Tom's Guide on Friend). The creepy ones reference things the agent could not have known (AppleInsider).

## 4. Lessons for Dom

1. **Default to a wall.** A fact may cross chats only on an explicit, logged reason, never because retrieval happened to find it.
2. **Tag every memory with its source chat and audience** (who was present). Run an outbound check on every cross-chat message: "was the target present, or authorised, when this was said?" Models cannot do this reliably by themselves (ConfAIde, PrivacyLens), so the check should be a separate step.
3. **The owner is the only free bridge.** Owner-bound pings ("someone in the group asked for you") are low-risk. Group-to-group and friend-to-friend carrying should need the owner's yes, or be limited to things the source person already said publicly.
4. **Never make speaking the default.** Muse's "engage between sessions" prompt produced invented messages. Make "stay silent" the baseline and require a concrete, checkable trigger (a pending request, a stored follow-up, an event). Add a nothing-to-say exit.
5. **Gate speaking separately.** LLMs over-speak zero-shot (Speak or Stay Silent). Use a cheap "should I speak" judge with a rate limit and quiet hours.
6. **Follow-ups should cite what the person said.** "How did the interview go?" works because they told him. Anything Dom could not have learned from that person in that chat feels like surveillance.
7. **Let users define and review proactivity.** Pulse's replacement and Pi's settings are user-owned. Give each chat an easy per-chat off switch, and a "why did you say this?" answer.
8. **Keep an audit trail.** Record every cross-chat flow (what, from where, to where, why) so a leak is explainable and reversible.
