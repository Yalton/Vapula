// Stand-in for the Canvas websocket context: the renderers import one type, and
// use-send-message calls the hook (null means "outside a conversation provider").
export type WebSocketConnectionState = "CONNECTING" | "OPEN" | "CLOSED" | "CLOSING";
export const useConversationWebSocket = () =>
  null as null | { sendMessage: (m: unknown) => Promise<{ queued: boolean }> };
