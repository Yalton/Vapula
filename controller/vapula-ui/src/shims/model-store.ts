import { create } from "zustand";

type ModelEntry = { anchorEventId: string | null };

export const useModelStore = create<{ entriesByConversation: Record<string, ModelEntry[]> }>(() => ({
  entriesByConversation: {},
}));
