import { spawnSync } from "node:child_process"

function callHC(payload) {
  if (process.env.HC_AGENT_HARNESS !== "opencode") return {}
  const result = spawnSync("hc-hook-opencode", [], {
    input: JSON.stringify(payload),
    encoding: "utf8",
    env: process.env,
    timeout: 3000,
  })
  if (result.status !== 0 || !result.stdout) return {}
  try { return JSON.parse(result.stdout) } catch { return {} }
}

function sessionID(event) {
  return event?.properties?.info?.id || event?.properties?.sessionID || ""
}

export const HeroCode = async ({ directory }) => ({
  event: async ({ event }) => {
    if (["session.created", "session.updated"].includes(event?.type)) {
      callHC({ action: "bind", session_id: sessionID(event), directory })
    }
  },
  "experimental.chat.system.transform": async (input, output) => {
    const result = callHC({
      action: "context",
      source: "turn",
      session_id: input?.sessionID || "",
      directory,
    })
    if (result.context) output.system.push(result.context)
  },
  "experimental.session.compacting": async (input, output) => {
    const result = callHC({
      action: "context",
      source: "compact",
      session_id: input?.sessionID || "",
      directory,
    })
    if (result.context) output.context.push(result.context)
  },
})
