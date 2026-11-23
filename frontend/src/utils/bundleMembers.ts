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
