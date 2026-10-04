// Upstream's ConversationService is the Canvas API client; only the cached
// current conversation is read by renderers, and the messenger has none.
const ConversationService = {
  getCurrentConversation: () =>
    undefined as
      | { id: string; title?: string; workspace?: { working_dir?: string } }
      | undefined,
};
export default ConversationService;
