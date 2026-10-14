import { AgentState } from "#/types/agent-state";

// Upstream derives these from the live websocket; the thread view is a replay,
// so the agent is never "running" from the renderer's point of view.
export const useAgentState = () => ({ curAgentState: AgentState.AWAITING_USER_INPUT });
export const usePlanningAgentState = () => ({
  curPlanningAgentState: AgentState.AWAITING_USER_INPUT,
  curAgentState: AgentState.AWAITING_USER_INPUT,
  localPlanningConversationId: null as string | null,
  isPlanningAgentRunning: false,
});
