# Side threads

A side thread is a short conversation off one message, with its own history, so a tangent doesn't push the main chat
out of Dom's window. Dom still sees the main chat's latest lines while he answers in a side thread, and leaves one
line on where the thread stands, which the main chat's turns read, so he can bring the outcome up later. Nothing from
a side thread reaches another chat.

## Start one in Telegram

Reply to a message with `/side`, and, if you like, what you want to say. Anyone Dom answers in a chat can use it
there. What you get depends on the chat:

- **A DM, or a group without topics:** a reply chain. Your `/side` message joins it, Dom's first answer replies to
  it, and any later message that replies to a message in the chain joins it too. A message that replies to nothing
  stays in the main chat. A bare `/side` only gets a hint, since the chain starts from what you write.
- **A private chat with topic mode on** (set in BotFather): Dom opens a topic named after the message and quotes it
  there. A topic you open yourself is a side thread too.
- **A forum group:** Dom says to start a topic, and doesn't open one himself.

See [Side threads in Telegram](../reference/commands.md#side-threads-in-telegram) for the details.

## Start one on the dashboard

In your DM on **Talk**, point at a message (on a phone, tap the faint icon beside it) and choose **Start a side thread
from this message**. The thread opens beside the conversation on a wide screen, and in its place on a phone, with the
message it started from on top. It exists once you send its first message, which goes to Telegram as a reply to that
message, so you can carry on from either place. Side threads started in Telegram show on the dashboard the same way.
See [Side threads](../reference/dashboard.md#side-threads).

## What a side thread can and can't do

- In a group or a friend's DM, the line a side thread leaves for the main chat never quotes the chat, and a message
  from your private scope never names or opens a thread there.
- A side thread is named after the start of its message. If that message is deleted, or is a reply Dom made under a
  status you later withdrew, the thread is just called "Side thread" from then on, everywhere. A turn Dom answers
  with your status in view leaves no new line for the main chat: the last one stands.
- A side thread's reply reads the main chat's latest lines and the message it started from. If those hold something
  from outside (a forwarded message, a web page Dom read), the reply's actions ask you first, as in the main chat
  ([Outside content](../concepts/privacy.md#outside-content)).
