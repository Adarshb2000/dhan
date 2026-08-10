import { Fragment, useMemo, useState } from 'react'
import CategoryNode, { DropZone } from './CategoryNode.jsx'

// The drag-drop root. Owns:
//  - `expanded`: which node ids are open (collapsed by default on load)
//  - `draggedId` / `dragState`: the in-flight drag and its current drop target
// The page supplies onReorder / onReparent which hit the backend and reload.
export default function CategoryTree({
  roots,
  onReorder,
  onReparent,
  onAddChild,
  onEdit,
  onDelete,
}) {
  const [expanded, setExpanded] = useState(() => new Set())
  const [draggedId, setDraggedId] = useState(null)
  const [dragState, setDragState] = useState(null) // node id currently hovered
  const [dropZone, setDropZone] = useState(null) // { parentId, index }

  // Flat id -> node map for ancestry checks (a node cannot be dropped under
  // itself or its own descendant — the backend 409s, but we avoid the bad UX).
  const byId = useMemo(() => {
    const map = new Map()
    function visit(node) {
      map.set(node.id, node)
      ;(node.children || []).forEach(visit)
    }
    ;(roots || []).forEach(visit)
    return map
  }, [roots])

  function isInSubtree(ancestorId, nodeId) {
    const ancestor = byId.get(ancestorId)
    const node = byId.get(nodeId)
    if (!ancestor || !node) return false
    return node.path === ancestor.path || node.path.startsWith(`${ancestor.path}/`)
  }

  function toggle(id) {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  function handleDragStart(e, node) {
    setDraggedId(node.id)
    setDropZone(null)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', node.id)
  }

  function handleDragEnd() {
    setDraggedId(null)
    setDragState(null)
    setDropZone(null)
  }

  // --- Reorder / reparent within a sibling list (drop between rows) ---
  function handleZoneDragOver(e, parentId, index) {
    if (draggedId == null) return
    e.preventDefault()
    e.stopPropagation()
    if (isInSubtree(draggedId, parentId)) return // dropping into own subtree
    setDropZone({ parentId, index })
    setDragState(null)
  }

  function handleZoneDragLeave() {
    setDropZone(null)
  }

  function handleZoneDrop(e, parentId, index) {
    e.preventDefault()
    e.stopPropagation()
    if (draggedId == null) return
    if (isInSubtree(draggedId, parentId)) return
    const dragged = byId.get(draggedId)
    if (!dragged) return
    if (dragged.parent_id === parentId) {
      // Same siblings: pure reorder at that index.
      onReorder(draggedId, index)
    } else {
      // Different parent: move + place at index in the new sibling list.
      onReparent(draggedId, parentId, index)
    }
    handleDragEnd()
  }

  // --- Drop onto a node = reparent under it (append at end) ---
  function handleNodeDragOver(e, node) {
    if (draggedId == null) return
    e.preventDefault()
    e.stopPropagation()
    if (isInSubtree(draggedId, node.id)) return // self or own descendant
    setDragState(node.id)
    setDropZone(null)
  }

  function handleNodeDragLeave() {
    setDragState(null)
  }

  function handleNodeDrop(e, node) {
    e.preventDefault()
    e.stopPropagation()
    if (draggedId == null) return
    if (draggedId === node.id || isInSubtree(draggedId, node.id)) return
    onReparent(draggedId, node.id, null)
    handleDragEnd()
  }

  const nodeProps = {
    onToggle: toggle,
    onAddChild,
    onEdit,
    onDelete,
    isExpanded: (id) => expanded.has(id),
    draggedId,
    dragState,
    dropZone,
    onDragStart: handleDragStart,
    onDragEnd: handleDragEnd,
    onNodeDragOver: handleNodeDragOver,
    onNodeDragLeave: handleNodeDragLeave,
    onNodeDrop: handleNodeDrop,
    onZoneDragOver: handleZoneDragOver,
    onZoneDragLeave: handleZoneDragLeave,
    onZoneDrop: handleZoneDrop,
  }

  return (
    <ul className="category-tree">
      {roots.length === 0 && <li className="muted">No categories yet.</li>}
      <DropZone
        index={0}
        parentId={null}
        zone={dropZone}
        onZoneDragOver={handleZoneDragOver}
        onZoneDragLeave={handleZoneDragLeave}
        onZoneDrop={handleZoneDrop}
      />
      {roots.map((root, index) => (
        <Fragment key={root.id}>
          {index > 0 && (
            <DropZone
              index={index}
              parentId={null}
              zone={dropZone}
              onZoneDragOver={handleZoneDragOver}
              onZoneDragLeave={handleZoneDragLeave}
              onZoneDrop={handleZoneDrop}
            />
          )}
          <CategoryNode node={root} depth={0} isRoot={!root.parent_id} {...nodeProps} />
        </Fragment>
      ))}
      <DropZone
        index={roots.length}
        parentId={null}
        zone={dropZone}
        onZoneDragOver={handleZoneDragOver}
        onZoneDragLeave={handleZoneDragLeave}
        onZoneDrop={handleZoneDrop}
      />
    </ul>
  )
}
