// Phase 22.21: the head of Review's "Waiting for their payment" section. An order mail names no card or account, so it is
// kept until the bank or wallet message of its payment arrives. Nothing here needs the owner; the buttons are for a sender
// whose mail the owner would rather book by hand, or drop.
export default function PaymentWaiting({ groups, busy, onAssign, onDismiss }) {
  return (
    <div className="review-waiting">
      <p className="review-waiting__copy">
        An order mail with no card or account number. It joins its payment when the bank or wallet message arrives.
      </p>
      {groups.length > 0 && (
        <ul className="model-groups__list" aria-label="Waiting for their payment, by sender">
          {groups.map((group) => (
            <li key={group.key} className="model-group glass">
              <div className="model-group__head">
                <span className="model-group__name">
                  {group.kind === 'sms' ? `${group.label} messages` : `Mail from ${group.label}`} · {group.count}{' '}
                  {group.count === 1 ? 'order' : 'orders'}
                </span>
              </div>
              <div className="model-group__actions">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={busy}
                  aria-label={`Book all ${group.count} from ${group.label} on an account`}
                  onClick={() => onAssign(group)}
                >
                  Book it on an account…
                </button>
                <button
                  type="button"
                  className="btn btn-danger"
                  disabled={busy}
                  aria-label={`Dismiss all ${group.count} from ${group.label}`}
                  onClick={() => onDismiss(group)}
                >
                  Dismiss
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
