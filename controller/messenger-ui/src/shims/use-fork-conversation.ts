type ForkVariables = {
  sourceConversationId: string;
  eventId: string | number;
  editText?: string;
  title?: string;
};
type ForkResult = { info: { id: string }; excluded: boolean };
type ForkCallbacks = {
  onSuccess?: (result: ForkResult) => void;
  onError?: (e: unknown) => void;
  onSettled?: () => void;
};

// Forking is a Canvas feature; the messenger never forks.
export const useForkConversation = () => ({
  mutate: (_vars: ForkVariables, _cb?: ForkCallbacks) => {},
  isPending: false,
});
