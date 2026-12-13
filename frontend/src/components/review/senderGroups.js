// Review's sender groups (Phases 22.18 and 22.21): the items of one sender, from the `sender_group` a read carries.

// A group per sender of the given items. Two addresses of one domain read apart by the part before the "@"
// ("amazonpay.in (no-reply)"), when the read stored it; a group of reads from before that keeps its plain label.
export function buildGroups(items) {
  const byKey = new Map()
  for (const item of items) {
    const ref = item.parsed?.sender_group
    if (!ref?.hash) continue
    const key = `${ref.kind}:${ref.hash}`
    if (!byKey.has(key)) byKey.set(key, { key, kind: ref.kind, domain: ref.label || 'Sender', local: ref.local || null, count: 0, ids: [] })
    const group = byKey.get(key)
    group.count += 1
    group.ids.push(item.id)
  }
  const groups = [...byKey.values()]
  const sharing = new Map()
  for (const g of groups) sharing.set(g.domain, (sharing.get(g.domain) || 0) + 1)
  for (const g of groups) g.label = sharing.get(g.domain) > 1 && g.local ? `${g.domain} (${g.local})` : g.domain
  return groups.sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
}
