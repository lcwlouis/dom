# How Dom works

A Telegram message passes through chat approval, the reply decision and the model before any reply is sent.
The dashboard lets you see the outcome of those steps.

1. **Receive.** Dom records the message and checks the chat's approval and presence. A new group or a stranger's
   DM starts pending. An approved chat can be online, offline or asleep. [Groups and friends](../guides/groups-and-friends.md).
2. **Decide.** In a chat where Dom can respond, the reply check helps decide whether to reply, react or
   stay quiet. The turn uses recent messages from that chat and the notes it can read. [Memory](memory.md).
3. **Compose.** For a reply, the chat model uses the persona and preset. Available tools depend on the chat
   and your settings. The privacy check can hold a reply that appears to reveal material from another chat.
   [Privacy](privacy.md#the-privacy-check).
4. **Send and maintain.** Telegram delivers any reply. Dom can make notes from conversations and run work
   such as reflection and memory checks in the background. Limits apply according to the work and chat.
   [Spend limits](../guides/spend-limits.md).

In the dashboard, **Today** shows presence and **Settings → Turn log** shows what each turn did. See the
[dashboard reference](../reference/dashboard.md) for where to review work and memory changes.
