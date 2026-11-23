import type { BoardObject } from '@/types/api'

/** The hosts a bundle stands for now: on an automap board a location bundle
 * also holds the hosts that joined it at its place. */
export function bundleHosts(obj: BoardObject): string[] {
  return obj.live_bundle_hosts ?? obj.bundle_hosts ?? []
}

/** The Livestatus filter selecting a dyngroup's members now. */
export function memberFilter(obj: BoardObject): string | null {
  return obj.live_object_filter ?? obj.object_filter ?? null
}

/** The bundle that stands in for each bundled host, by host name. By default
 * only the stored members, whose own markers are hidden behind the bundle;
 * ``live`` adds the hosts that joined a location bundle at its place. */
export function bundleByHost(objects: BoardObject[], live = false): Map<string, BoardObject> {
  const byHost = new Map<string, BoardObject>()
  for (const o of objects) {
    if (!o.bundle_kind) continue
    const hosts = live ? bundleHosts(o) : (o.bundle_hosts ?? [])
    for (const h of hosts) if (!byHost.has(h)) byHost.set(h, o)
  }
  return byHost
}

/** The bundle a host object is hidden behind, if any. */
export function hidingBundle(
  obj: BoardObject,
  byHost: Map<string, BoardObject>
): BoardObject | undefined {
  return obj.type === 'host' && obj.host_name ? byHost.get(obj.host_name) : undefined
}
