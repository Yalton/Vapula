import { create } from "zustand";

// The harvested renderers read a handful of conversation-level flags and call a few
// setters. The messenger has none of Canvas's interactive state, so every flag is
// inert (undefined) and the state type is deliberately loose.
export type ConversationTab = string;
export type ConversationMode = string;

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export const useConversationStore = create<Record<string, any>>(() => ({}));
export default useConversationStore;
