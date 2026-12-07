# Dashboard reference

Use the dashboard to talk to Dom, see what needs a decision and manage the home. Follow the
[dashboard guide](../guides/dashboard.md) to enable it.

The dashboard opens on **Chat**. The sidebar on a desktop, and the menu on a phone, have four destinations. Each one
has its pages as tabs under its header.

| Destination | Pages | What you find there |
| --- | --- | --- |
| **Chat** | **Talk**, **Chats** | Talk is the same private conversation you have with Dom in Telegram, with turn details available, and can open any approved chat. Chats lists approved and pending chats, with presence, presets, personality and a card for sticker sets. |
| **Today** | **Today**, **Tasks**, **Reminders**, **Jobs**, **Own work** | Presence, today's vibe, goals and recent activity, then what Dom is doing for you: desktop tasks, reminders, scheduled jobs, his own work and skills. |
| **Library** | **Memory**, **Review**, **World**, **Briefs**, **Files**, **Media** | Notes and persona, edits and imports to review, Dom's routines and places, the briefs he wrote, the shared workspace and the projects he builds (read-only, with their recent commits and checks), and saved media and exports. |
| **Settings** | **Settings**, **Access**, **Plugins**, **Spend**, **Usage**, **Activities**, **Carried history**, **Context**, **Turn log** | Models, providers, permissions and services; saved logins and approvals history; plugins and spend; what other chats may know about you, where enabled; and the turn log. |
| **Waiting for you** | | Pending decisions across chats, memory and tasks, at the foot of the sidebar and the top of the phone menu. |

Today is at `/app/today` and Talk at `/app`; an old `/app/talk` link still opens Talk. Every other page keeps its
address, so links in Telegram messages and older bookmarks still open it.

Use dashboard search to find messages, notes and other items. Meaning search needs a configured embedding
model. See the [configuration reference](configuration.md#models).
