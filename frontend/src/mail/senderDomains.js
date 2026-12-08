// Sender domains used to build the "forward only financial mail" filter on the Connect email page.
// Edit these lists to add or remove senders. Keep the broker list in step with the backend's
// INVESTMENT_SENDER_DOMAINS default (backend/app/config.py).

export const SENDER_DOMAIN_GROUPS = [
  {
    label: 'Brokers and depositories',
    domains: [
      'zerodha.com',
      'zerodha.net',
      'groww.in',
      'cdslindia.com',
      'cdslstatement.com',
      'nsdl.co.in',
      'nsdl.com',
      'camsonline.com',
      'kfintech.com',
      'upstox.com',
      'angelone.in',
    ],
  },
  {
    label: 'Banks',
    domains: [
      'hdfcbank.net',
      'hdfcbank.com',
      'icicibank.com',
      'sbi.co.in',
      'axisbank.com',
      'kotak.com',
      'yesbank.in',
      'idfcfirstbank.com',
      'indusind.com',
      'pnbindia.in',
      'bankofbaroda.co.in',
      'canarabank.com',
      'federalbank.co.in',
      'rblbank.com',
      'aubank.in',
      'hsbc.co.in',
      'sc.com',
    ],
  },
  {
    label: 'Cards',
    domains: ['sbicard.com', 'americanexpress.com', 'welcome.americanexpress.com', 'onecard.in', 'slice.com'],
  },
  {
    label: 'UPI and wallets',
    domains: ['phonepe.com', 'paytm.com', 'paytmbank.com', 'amazonpay.in', 'freecharge.in', 'mobikwik.com', 'cred.club'],
  },
  {
    label: 'Receipts',
    domains: ['swiggy.in', 'zomato.com', 'uber.com', 'olacabs.com', 'amazon.in', 'flipkart.com', 'bigbasket.com', 'irctc.co.in'],
  },
]

export function allSenderDomains() {
  return [...new Set(SENDER_DOMAIN_GROUPS.flatMap((g) => g.domains))]
}

// The text to paste into the "From" box of a Gmail filter.
export function buildFromQuery() {
  return allSenderDomains().join(' OR ')
}
