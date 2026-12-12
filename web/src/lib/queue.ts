/** The owner's queue in words, the same on every surface: what needs a decision, apart from messages that send by
 * themselves after their undo window (which never wait for approval). */
export const plural = (n: number, one: string, many: string) => (n === 1 ? one : many);

export const needInput = (decisions: number) => `${decisions} ${plural(decisions, "needs", "need")} input`;
export const sendsByItself = (sends: number) => `${sends} ${plural(sends, "message sends", "messages send")} by itself`;

/** "2 need input, 1 message sends by itself", leaving out the part that is zero ("" when both are). */
export function queueSentence(decisions: number, sends: number): string {
  return [decisions ? needInput(decisions) : "", sends ? sendsByItself(sends) : ""].filter(Boolean).join(", ");
}
