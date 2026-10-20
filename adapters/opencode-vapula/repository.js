export function repositoryFromRemote(remote, allowedHost) {
  let host, path
  try {
    const url = new URL(remote)
    host = url.hostname
    path = url.pathname
  } catch {
    const scp = remote.match(/^[^@]+@([^:]+):(.+)$/)
    if (!scp) return undefined
    host = scp[1]
    path = scp[2]
  }
  if (host.toLowerCase() !== allowedHost.toLowerCase()) return undefined
  const parts = path.replace(/^\//, "").replace(/\.git$/, "").split("/")
  if (parts.length !== 2 || parts.some((part) => !/^[A-Za-z0-9_.-]+$/.test(part))) return undefined
  return parts.join("/")
}
