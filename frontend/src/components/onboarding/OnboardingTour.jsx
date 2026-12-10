import { useState } from 'react'
import '../layout/Shell.css'

const CARDS = [
  { icon: '▦', title: 'Your money at a glance', body: 'The dashboard shows what you spent, what is left in your budgets and where it went, always net of what friends owe you.' },
  { icon: '+', title: 'Add things fast', body: 'Tap the + button to add a transaction, upload a receipt or paste a bank SMS. Paisa reads them for you.' },
  { icon: '✓', title: 'Review what the AI finds', body: 'Anything it is unsure about waits in Review under More. Approve, edit or discard in a tap.' },
  { icon: '⇄', title: 'Splits and budgets', body: 'Split a bill with friends, track who owes whom, and set budgets that warn you before you overspend.' },
]

export function onboardingKey(userId) {
  return `paisa_onboarded_${userId}`
}

export default function OnboardingTour({ userId, onDone }) {
  const [index, setIndex] = useState(0)
  const card = CARDS[index]
  const last = index === CARDS.length - 1

  function finish() {
    localStorage.setItem(onboardingKey(userId), '1')
    onDone()
  }

  return (
    <div className="onboarding" role="dialog" aria-modal="true" aria-label="Welcome tour">
      <div className="onboarding__card glass-strong animate-scale-in" key={index}>
        <span className="onboarding__icon accent-text" aria-hidden="true">
          {card.icon}
        </span>
        <h2 className="onboarding__title">{card.title}</h2>
        <p className="onboarding__body">{card.body}</p>
        <div className="onboarding__dots" aria-hidden="true">
          {CARDS.map((_, i) => (
            <span key={i} className={`onboarding__dot${i === index ? ' onboarding__dot--active' : ''}`} />
          ))}
        </div>
        <div className="onboarding__actions">
          <button type="button" className="btn btn-secondary" onClick={finish}>
            Skip
          </button>
          <button type="button" className="btn btn-primary" onClick={last ? finish : () => setIndex(index + 1)}>
            {last ? 'Get started' : 'Next'}
          </button>
        </div>
      </div>
    </div>
  )
}
