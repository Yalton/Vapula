// Upstream fetches user settings; the critic display only reads agent_settings.
export const useSettings = () => ({
  data: undefined as { agent_settings?: Record<string, unknown> | null } | undefined,
});
