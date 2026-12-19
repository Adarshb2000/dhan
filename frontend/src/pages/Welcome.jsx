import { useState } from 'react'
import { Link } from 'react-router-dom'
import AccessRequestModal from '../components/public/AccessRequestModal.jsx'
import './Auth.css'
import './Welcome.css'

const ENTRIES = [
  ['A bank SMS', 'A transaction with its account, merchant and category'],
  ['A payment email', 'The same, read from the mail'],
  ['A receipt photo or PDF', 'What the money bought, matched to its payment'],
  ['A holdings file from your broker', 'Your portfolio, with daily closing prices'],
]

const FEATURES = [
  ['Accounts', 'Bank accounts, cards, wallets, cash and brokerages, each with a balance worked out from its transactions.'],
  ['Budgets', 'Limits by week, month or longer, tracked against a category tree you arrange yourself.'],
  ['Splits', 'Note who owes you and whom you owe. Money owed back to you does not count as your spending.'],
  ['Currencies', 'Record spending in other currencies and see totals in your own.'],
  ['Review', 'Anything the app is unsure about waits for you to approve, edit or discard it.'],
  ['On your phone', 'Made for a phone first. Install it from the browser like an app.'],
]

const DATA = [
  ['It is self-hosted.', 'Paisa runs on a server its owner controls, and your transactions are stored in the database on that server.'],
  ['The AI can run there too.', 'The small models that read messages and receipts can run on the same machine, without a graphics card.'],
  ['Saved document passwords are encrypted.', 'They open your locked statements and are never shown again.'],
]

export default function Welcome() {
  const [asking, setAsking] = useState(false)

  return (
    <div className="welcome">
      {asking && <AccessRequestModal onClose={() => setAsking(false)} />}

      <header className="welcome__bar">
        <span className="welcome__brand">Paisa</span>
        <Link to="/login" className="btn btn-secondary">
          Sign in
        </Link>
      </header>

      <main id="main" tabIndex={-1}>
        <section className="welcome__hero">
          <div>
            <h1 className="welcome__title">The household ledger that fills itself in.</h1>
            <p className="welcome__lead">
              Paisa is a self-hosted expense tracker. It reads your bank messages, emails and receipts, and writes them down as
              transactions you can check.
            </p>
            <div className="welcome__actions">
              <button type="button" className="btn btn-primary" onClick={() => setAsking(true)}>
                Interested? Request access
              </button>
            </div>
          </div>

          <table className="welcome__ledger">
            <thead>
              <tr>
                <th scope="col">You have</th>
                <th scope="col">Paisa writes down</th>
              </tr>
            </thead>
            <tbody>
              {ENTRIES.map(([source, entry]) => (
                <tr key={source}>
                  <th scope="row">{source}</th>
                  <td>{entry}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>

        <section className="welcome__section" aria-labelledby="welcome-features">
          <h2 id="welcome-features">What it keeps track of</h2>
          <dl className="welcome__features">
            {FEATURES.map(([term, text]) => (
              <div key={term}>
                <dt>{term}</dt>
                <dd>{text}</dd>
              </div>
            ))}
          </dl>
        </section>

        <section className="welcome__section" aria-labelledby="welcome-data">
          <h2 id="welcome-data">Where your data stays</h2>
          <ul className="welcome__data">
            {DATA.map(([claim, text]) => (
              <li key={claim}>
                <strong>{claim}</strong> {text}
              </li>
            ))}
          </ul>
        </section>
      </main>
    </div>
  )
}
