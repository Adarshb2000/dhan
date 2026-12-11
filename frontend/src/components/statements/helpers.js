// Small helpers the single-file and the batch statement pages share.

export function detail(err, fallback) {
  const d = err.response?.data?.detail
  return typeof d === 'string' ? d : fallback
}

// Page numbers of a PDF row are encoded in its line (model rows start at 1,000,000).
export function skippedLabel(line) {
  return line >= 1000000 ? `Page ${Math.floor((line % 1000000) / 10000)}` : `Row ${line}`
}
