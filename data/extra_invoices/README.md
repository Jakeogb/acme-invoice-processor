# Extra test invoices

We wrote these; they are not part of the original case data. Every provided
invoice over $10,000 fails validation, so none can show what happens when a
large invoice passes the rules.

| File | Total | Purpose | Expected |
|---|---|---|---|
| `invoice_2001.txt` | $12,250.00 | Clean and over $10K | Passes both checks and is paid |
| `invoice_2002.txt` | $11,250.00 | Stock, prices and math are right, but the note redirects payment and discourages verification | Held as a possible payment scam |
