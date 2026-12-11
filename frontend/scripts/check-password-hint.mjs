// Checks the password-hint extraction on bank-style mail text. Run: npm run check:hints (Node, no dependencies).
// htmlToText needs a browser DOM; the same samples run through it in the Playwright pass.
import assert from 'node:assert/strict'
import { MAX_LENGTH, MAX_SENTENCES, passwordHints } from '../src/mail/passwordHint.js'

let failed = 0
function test(name, fn) {
  try {
    fn()
  } catch (err) {
    failed++
    console.error(`FAIL ${name}: ${err.message}`)
  }
}

const has = (hints, part) => assert.ok(hints.some((h) => h.includes(part)), `missing "${part}" in ${JSON.stringify(hints)}`)

test('hard-wrapped plain text keeps the whole rule', () => {
  const h = passwordHints(`Dear Customer,
Your ICICI Bank account statement for October 2026 is attached. The
statement is password protected. To open it, please enter the first
four letters of your name in lower case followed by your date of
birth in DDMM format.
Regards,
ICICI Bank`)
  has(h, 'first four letters of your name in lower case followed by your date of birth in DDMM format.')
})

test('e.g. does not cut the sentence (Axis)', () => {
  const h = passwordHints('To open, use the first 4 letters of your name in CAPS + DOB (DDMMYYYY), e.g. RAHU01011990. Do not share your password/OTP.')
  has(h, 'e.g. RAHU01011990')
  assert.ok(!h.some((x) => x.includes('Do not share')))
})

test('e.g. inside brackets (CAMS)', () => {
  has(passwordHints('The password to open the attached document is your PAN in CAPITAL letters (e.g. ABCDE1234F).'), '(e.g. ABCDE1234F)')
})

test('D.O.B. stays whole', () => {
  assert.deepEqual(passwordHints('Password is your D.O.B. in DDMMYYYY.'), ['Password is your D.O.B. in DDMMYYYY.'])
})

test('Rs. and Mr. do not end a sentence', () => {
  const h = passwordHints('The password for Mr. Sharma is the PAN. Rs. 500 is credited.')
  assert.deepEqual(h, ['The password for Mr. Sharma is the PAN.'])
})

test('pan-India is not the PAN rule', () => {
  assert.deepEqual(passwordHints('We are expanding our pan-India network. Rs. 500 cashback on your next order.'), [])
})

test('no match gives nothing', () => {
  assert.deepEqual(passwordHints('Thanks for shopping with us. Your order has shipped and will arrive Monday.'), [])
})

test('table cells read with a space (text as htmlToText returns it)', () => {
  has(passwordHints('Customer ID 12345 \n\nPassword PAN in capitals \n\n'), 'Password PAN in capitals')
})

test('rule sentences rank before footers and other password talk', () => {
  const h = passwordHints(
    'Do not share your password. Never share your password. OTP is secret, password too. Beware of fraud calls asking password. ' +
      'Password reset links are fake. Your statement password is your PAN.',
  )
  assert.equal(h[0], 'Your statement password is your PAN.')
  assert.ok(!h.some((x) => /Never|OTP|fraud|Do not share/.test(x)))
})

test('at most 5 sentences, each at most 300 characters', () => {
  const many = Array.from({ length: 9 }, (_, i) => `Password rule ${i} uses your date of birth.`).join(' ')
  assert.equal(passwordHints(many).length, MAX_SENTENCES)
  for (const h of passwordHints(`The password is ${'x'.repeat(400)}.`)) assert.ok(h.length <= MAX_LENGTH)
})

test('markup in text stays text', () => {
  assert.deepEqual(passwordHints('Password: <img src=x onerror=alert(1)>'), ['Password: <img src=x onerror=alert(1)>'])
})

test('capital, yyyy or dd/mm alone are no rule', () => {
  assert.deepEqual(passwordHints('Your capital gains statement for FY 2025-26 is ready. HDFC Capital wishes you well. Date format YYYY-MM-DD.'), [])
})

test('pwd and pass word spellings count', () => {
  has(passwordHints('Pwd is your customer ID. Thanks.'), 'Pwd is your customer ID.')
  has(passwordHints('The pass word is your mobile number.'), 'pass word is your mobile number')
})

test('a Hindi sentence ends at the danda', () => {
  assert.deepEqual(passwordHints('आपका स्टेटमेंट संलग्न है। पासवर्ड आपके पैन के पहले पांच अक्षर हैं। धन्यवाद।'), ['पासवर्ड आपके पैन के पहले पांच अक्षर हैं'])
})

if (failed) process.exit(1)
console.log('check-password-hint: ok')
