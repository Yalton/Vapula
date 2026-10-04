import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import svgr from "vite-plugin-svgr";
import { fileURLToPath } from "node:url";

const here = (p: string) => fileURLToPath(new URL(p, import.meta.url));

// Harvested OpenHands code imports "#/..." paths. The aliases below send the
// app-state-coupled modules to inert shims (see scripts/harvest.py SHIMMED);
// everything else under "#/" resolves into the harvested tree. Keep this list,
// SHIMMED, and tsconfig.app.json "paths" in sync.
export default defineConfig({
  plugins: [react(), tailwindcss(), svgr()],
  resolve: {
    alias: [
      { find: "#/stores/conversation-store", replacement: here("./src/shims/conversation-store.ts") },
      { find: "#/stores/model-store", replacement: here("./src/shims/model-store.ts") },
      { find: "#/hooks/use-conversation-id", replacement: here("./src/shims/use-conversation-id.ts") },
      { find: "#/utils/custom-toast-handlers", replacement: here("./src/shims/toast.ts") },
      { find: "#/components/shared/buttons/conversation-confirmation-buttons", replacement: here("./src/shims/empty-component.tsx") },
      { find: "#/components/features/chat/model-messages", replacement: here("./src/shims/empty-component.tsx") },
      { find: "#/hooks/query/use-config", replacement: here("./src/shims/use-config.ts") },
      { find: "#/hooks/query/use-settings", replacement: here("./src/shims/use-settings.ts") },
      { find: "#/hooks/use-agent-state", replacement: here("./src/shims/use-agent-state.ts") },
      { find: "#/context/navigation-context", replacement: here("./src/shims/navigation-context.tsx") },
      { find: "#/contexts/active-backend-context", replacement: here("./src/shims/active-backend-context.tsx") },
      { find: "#/hooks/mutation/use-fork-conversation", replacement: here("./src/shims/use-fork-conversation.ts") },
      { find: "#/api/conversation-service/conversation-service.api", replacement: here("./src/shims/conversation-service.ts") },
      { find: "#/hooks/query/use-workspace-files", replacement: here("./src/shims/use-workspace-files.ts") },
      { find: "#/services/canvas-ui", replacement: here("./src/shims/canvas-ui.ts") },
      { find: "#/contexts/conversation-websocket-context", replacement: here("./src/shims/websocket-types.ts") },
      { find: "#/hooks/chat/use-slash-command", replacement: here("./src/shims/slash-command-types.ts") },
      { find: "#/hooks/mutation/conversation-mutation-utils", replacement: here("./src/shims/conversation-mutation-utils.ts") },
      { find: /^#\/i18n$/, replacement: here("./src/shims/i18n.ts") },
      { find: /^#\/(.*)$/, replacement: here("./src/openhands/$1") },
    ],
  },
  server: { proxy: { "/api": "http://localhost:8899", "/login": "http://localhost:8899" } },
});
