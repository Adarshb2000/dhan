import { Link } from 'react-router-dom'
import { formatDate } from '../../utils/format.js'
import { formatMoney } from '../../utils/money.js'
import './Statements.css'

// The rows of a statement preview. fileNames ({import id: file name}) names the file a repeated row of the
// same upload came from.
export default function RowsTable({ rows, fileNames }) {
  return (
    <div className="statement-table-wrap" tabIndex={0} role="region" aria-label="Statement rows">
      <table className="statement-table">
        <thead>
          <tr>
            <th>Date</th>
            <th>Description</th>
            <th className="statement-table__num">Amount</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.line} className={r.state === 'duplicate' ? 'statement-table__dup' : undefined}>
              <td className="statement-table__date">{formatDate(r.date)}</td>
              <td className="statement-table__desc">
                {r.description}
                {r.low_confidence && <span className="statement-table__low"> Read by the model, please check</span>}
              </td>
              <td className={`amount statement-table__num statement-table__amount statement-table__${r.direction}`}>
                {r.direction === 'debit' ? '-' : '+'}
                {formatMoney(r.amount)}
              </td>
              <td className="statement-table__status">
                {r.duplicate_in ? (
                  `Also in ${fileNames?.[r.duplicate_in.import_id] || 'an earlier file'}`
                ) : r.state === 'duplicate' && r.duplicate_of ? (
                  <Link to={`/transactions/${r.duplicate_of}`}>Already there</Link>
                ) : r.state === 'duplicate' ? (
                  'Already there'
                ) : r.state === 'added' ? (
                  'Added'
                ) : (
                  'New'
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
