import { Fragment } from 'react'
import { STAGES } from './model.js'
import useAnimatedNumber from './useAnimatedNumber.js'

function Count({ value }) {
  return <span className="pipeline__count">{useAnimatedNumber(value).toLocaleString('en-IN')}</span>
}

// The six stages joined by a flow line. While anything waits or is being read, small dots travel along the line.
// Each stage is a button: it filters the list below to that stage.
export default function StageStrip({ stages, active, selected, onSelect }) {
  return (
    <nav className={`pipeline card${active ? ' pipeline--running' : ''}`} aria-label="Pipeline stages">
      <ol className="pipeline__track">
        {STAGES.map((stage, i) => (
          <Fragment key={stage.id}>
            {i > 0 && (
              <li className="pipeline__link" aria-hidden="true">
                <span className="pipeline__rail" />
                <span className="pipeline__dot pipeline__dot--a" />
                <span className="pipeline__dot pipeline__dot--b" />
                <span className="pipeline__dot pipeline__dot--c" />
              </li>
            )}
            <li className="pipeline__cell">
              <button
                type="button"
                className={`pipeline__stage st st--${stage.id}`}
                aria-pressed={selected === stage.id}
                title={stage.hint}
                onClick={() => onSelect(selected === stage.id ? null : stage.id)}
              >
                <span className="pipeline__node" aria-hidden="true" />
                <Count value={stages[stage.id]} />
                <span className="pipeline__label">{stage.label}</span>
              </button>
            </li>
          </Fragment>
        ))}
      </ol>
    </nav>
  )
}
