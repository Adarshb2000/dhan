// A category's kind is its path root: the `income` tree, or anything else (expense).
// Mirrors backend app/categories/kinds.py::category_kind.
export function categoryKind(path) {
  return path === 'income' || (path || '').startsWith('income/') ? 'income' : 'expense'
}

// Kind a transaction type's components must have; transfers carry none.
export function kindForType(type) {
  return type === 'income' ? 'income' : 'expense'
}

export function categoriesOfKind(categories, kind) {
  return categories.filter((cat) => categoryKind(cat.path) === kind)
}
