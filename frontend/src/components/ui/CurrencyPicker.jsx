export const CURRENCIES = ['INR', 'USD', 'EUR', 'GBP', 'JPY', 'AED', 'SGD', 'AUD', 'CAD']

// Shared currency <select>. `readOnly` renders it disabled (R4: a
// transaction's currency follows its account and is not user-editable).
export default function CurrencyPicker({ id, value, onChange, readOnly = false }) {
  const options = CURRENCIES.includes(value) || !value ? CURRENCIES : [value, ...CURRENCIES]
  return (
    <select
      id={id}
      value={value}
      onChange={(e) => onChange?.(e.target.value)}
      disabled={readOnly}
      aria-readonly={readOnly || undefined}
    >
      {options.map((c) => (
        <option key={c} value={c}>
          {c}
        </option>
      ))}
    </select>
  )
}
