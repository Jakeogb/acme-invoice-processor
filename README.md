# Acme Invoice Processor

A working prototype that reads an invoice, checks it, decides whether it should
be paid, and pays it through a mock bank call. Clean invoices go straight
through. Anything doubtful stops, with the reason and the next step for a person.

This is my solution to the [Galatiq case](docs/case-brief.md).

![An invoice on hold because its notes redirect the payment](docs/images/held-invoice.jpg)

*This $11,250 test invoice is on hold because its notes redirect the payment and ask
Acme not to call to verify. The Acme branding is made up.*

## What it means for Acme

Acme loses $2M a year to manual processing, with a 30% error rate and 5-day
delays. The prototype targets each cause:

| Today | With this system |
|---|---|
| Staff retype every invoice | Text, PDF, CSV, JSON and XML are read automatically |
| Errors slip through | Vendor, stock, prices, math, currency and payment history are checked every time |
| Approval waits in email chains | An agent does the VP-level review, usually in under a minute |
| Problems are hard to trace | Every step and reason is logged, including which model was used |

The 20 sample files contain 16 different invoices:

| Decision | Invoices | Billed amount |
|---|---|---|
| Approved and paid | 6 | $29,115.00 |
| On hold for a person | 8 | $88,630.80 and €4,125.00 |
| Rejected | 2 | See INV-1003 and INV-1009 below |

The case data is deliberately full of problems, so this split doesn't predict
Acme's real automation rate or savings. A pilot should measure those (see
[Next steps](#next-steps)).

## Try it

**The app runs in two modes. You choose one when you start it:**

| | Regular mode | Offline mode |
|---|---|---|
| Start it with | no extra option | `--offline` |
| Who reviews invoices | Grok, with OpenAI as an optional backup | Simple stand-in code, not AI |
| Needs an API key and internet | Yes | No |
| Cost | Just over 1 cent per invoice in my tests | Free |

Everything else is the same: file reading, business rules, payments, logs and screens.
Offline mode lets you try the whole workflow without a key. It can't judge unusual
wording the way a real model does. The app's screens don't show the mode, but the
terminal does when it starts, and the logs record it for every invoice.

### 1. Install

You need Python 3.11 or newer; I tested this on 3.11 and 3.14.

Windows:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
```

macOS or Linux:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
```

The commands below are for Windows. On macOS or Linux, use `.venv/bin/python`.

### 2. Try it offline, with no key

```powershell
.venv\Scripts\python web.py --offline
```

Open http://127.0.0.1:8000 and drop in any file from `data/invoices/`. Press Ctrl+C in
the terminal to stop.

### 3. Run it with real AI

1. Copy the example settings file:

   ```powershell
   copy .env.example .env
   ```

   On macOS or Linux, use `cp .env.example .env`.
2. Open `.env` and paste your xAI key right after `XAI_API_KEY=`. Git ignores this file,
   so your key stays on your computer.
3. Start the app without `--offline`:

   ```powershell
   .venv\Scripts\python web.py
   ```

To add the backup, put an OpenAI key after `OPENAI_API_KEY=`. An OpenAI key also works
on its own. Without any key, regular mode stops and tells you what to add. It never
switches to offline mode by itself.

### Other commands

Add `--offline` to the first two to run them without a key.

| To do this | Run |
|---|---|
| Process one invoice from the command line | `.venv\Scripts\python main.py --invoice_path=data/invoices/invoice_1001.txt` |
| Process every sample | `.venv\Scripts\python main.py --invoice_path=data/invoices` |
| Clear payments and repeat a run | add `--reset_payments` |
| Run the tests (free, no key) | `.venv\Scripts\python -m pytest` |
| See every option | `.venv\Scripts\python main.py --help` |

The database is created on first use. An invoice is only paid once, so running
the same file again skips it as a duplicate.

**Skipped is not the same as on hold.** Skipped means an exact repeat of a bill that was
already paid, so there is nothing to do. On hold means it is not paid and a person needs
to decide. A repeat with a different item, price or total goes on hold. So does a bill
that matches a paid one except for its invoice number or vendor. A real repeat order can
look like that too, so a person decides.

**A rejected bill stays rejected.** Adding the same bill again rejects it again. A
corrected version with the same invoice number goes on hold, so a person sees it.

You can also save files to the `inbox/` folder while the app is running. **That folder
stands in for Acme's invoice email:** new files are checked without a click, then moved
to `inbox/checked/`.

Results are saved in `logs/`: one JSON file per invoice, plus `audit.jsonl` with
every step. Add `--json` to print results as JSON.

## How it works

```mermaid
flowchart LR
    A[Read] --> B[Check rules]
    B --> C[Automatic review]
    C --> D[Double-check]
    D -->|"disagrees, once"| C
    D -->|"over $10K"| E[Second check]
    E -->|"misread, once"| A
    D -->|"$10K or less"| F{Decide}
    E --> F
    F -->|"approve"| G[Pay]
    F -->|"hold or reject"| H[Log the reason]
```

| Agent | Job |
|---|---|
| **Reader** | Reads text and PDF invoices. Fixed rules read them too, and any difference is looked at again. |
| **Reviewer** (Automatic review) | Plays the VP: decides whether to pay, and explains why |
| **Critic** (Double-check) | Challenges that decision; the reviewer can reconsider once |
| **Second checker** | For totals over $10K, goes back to the original document and looks up stock and payment history with tools |

[LangGraph](https://github.com/langchain-ai/langgraph) runs the flow. Agents return
structured data, and both loops are capped so they can't run until they get a "yes".

Almost all the time goes to waiting for the AI, so up to 10 invoices are checked at
once. Copies and revisions of the same invoice take turns, so none is paid twice.

### The main design choice: AI can stop a payment, but can't force one

Fixed code handles approved vendors, stock, math, prices, tax and shipping limits,
dates, currency, duplicates, earlier rejections and common payment-scam wording, and it has the last word over the agents. The agents can turn an approval into
a hold, but can't clear a failed check. That matters because invoices are written by
outsiders, and one could include text meant to talk the AI into paying.

**A person settles the holds.** Approve and pay, and Reject, are on every invoice that
is on hold, and only a VP or above can use them. This prototype has no login, so it
assumes the person using it is a VP; the role check is in
[`approvals.py`](invoice_processor/approvals.py). An approval can pay a repeat
order that looks like an earlier bill, but never the same invoice number twice for one
vendor. The log records who decided.

**Only approved vendors are paid automatically.** A fake company can copy a real
invoice's items and prices, but it isn't on Acme's list, so its bill is held. If the name
is close to a real vendor's, the reason says so. Names are standardized first, in the same
step as dates and amounts: "Widgets, Inc." and "Widgets Incorporated" match, but "Widgets
LLC" doesn't, because it can be a different company.

The same caution covers failures:

- **Grok is down:** OpenAI takes over for that invoice. It never gives a second
  opinion on a decision Grok already made.
- **Both are down:** the invoice is held. The app never switches to offline mode
  on its own.
- **The bank's answer is unclear:** the invoice is held, not paid again.

## Decisions on the sample invoices

| Invoice | Decision | Main reason |
|---|---|---|
| 1001, 1004, 1006, 1011, 1012, 1015 | Approve | Passed every check |
| 1002 | Hold | 20 GadgetX billed, 5 in stock |
| 1005, 1007, 1013 | Hold | More billed than in stock; 1007 and 1013 also have a wrong total |
| 1008, 1016 | Hold | Items not in inventory; the vendor on 1008 isn't approved either |
| 1010 | Hold | WidgetA priced 20% above reference |
| 1014 | Hold | Billed in euros |
| 1003 | Reject | $100,000 for an out-of-stock item, plus several fraud signs |
| 1009 | Reject | No vendor, negative quantity and total |

INV-1011, 1012 and 1013 each come in two formats, and a bill is only paid once. The
revised INV-1004 is held if the original was already paid; if not, it can be paid.

Every sample over $10K fails a rule, so I added
[two test invoices](data/extra_invoices/README.md): one clean, one suspicious.

## Assumptions

The brief leaves these open. Limits are in
[`config.py`](invoice_processor/config.py).

| Question | My answer | Why |
|---|---|---|
| Is "hold" allowed? | Yes, alongside approve and reject | Rejecting a valid bill because Acme's data is wrong just moves the problem |
| What does stock mean on a bill? | Evidence that the goods arrived | This pays bills; it isn't a store deciding what it can sell |
| What is "additional scrutiny"? | A second, stricter check by an agent | The brief says to simulate the VP. One setting requires human sign-off over $10K. |
| What is a fair price? | WidgetA $250, WidgetB $500, GadgetX $750; hold above 10% over | Inferred from the samples, because there is no price list |
| Which vendors are approved? | The sample vendors, except Fraudster LLC and NoProd Industries | There is no vendor list. Those two only bill for items Acme doesn't have. |
| How much tax and shipping is normal? | Hold above 15% tax or 20% shipping | The highest in the samples are 10% and about 2% |
| What about impossible dates? | Hold if due before it was issued, or dated in the future | The document contradicts itself, so the vendor should correct it |
| What about a wrong total? | Hold | The system shouldn't quietly correct a bill and pay it |
| What about late invoices? | Warn only | Being late doesn't make a bill wrong |

## Testing

**269 automated tests** cover the rules, file formats, workflow, approvals, failover,
command line, web app and inbox folder. They use stand-ins for the AI, so they are free
and need no key.

I also tested with live models. In the final run, `grok-4.3` processed all 22 files (the
20 samples and my two test invoices) in 78 seconds, with the expected decision on every
one. That is encouraging, but it's a small sample that I also used during development.

## Limits

- Scanned PDFs without text are held, because there is no OCR.
- Payments don't reduce stock, so two invoices could bill for the same goods.
- The approved vendor list has names only, not bank details, so it can't tell when
  someone uses a real vendor's name. There is no screen for adding vendors yet; the
  starting list is in `database.py`.
- A large bill split into smaller, different ones under $10K skips the second check.
- The app runs on one computer and has no login, so it treats whoever uses it
  as a VP. The inbox is a folder, not real email.
- With real AI, invoice text goes to xAI, and to OpenAI if the backup is used.
  Acme would need to approve both.

I left out real email and bank connections, currency conversion and cloud hosting
to get the full workflow working first.

## Next steps

1. **Run alongside staff without paying.** Compare decisions on real invoices, and
   measure the automation rate, wrong approvals and time saved.
2. **Match purchase orders and receiving records,** which replaces the stock
   assumption with real evidence.
3. **Add bank details to the approved vendor list,** and only pay the account on file.
   That is the strongest defense against redirected payments and borrowed names.
4. **Connect Acme's sign-in,** so approvals carry a real name and role.
5. **Connect the real inbox and the bank** once the results earn it, starting with small
   invoices.

## Code guide

| File in `invoice_processor/` | What it does |
|---|---|
| `workflow.py` | The flow and the final decision |
| `readers.py`, `normalize.py`, `intake.py` | Read files and compare the two readings |
| `validation.py` | Business rules |
| `agents.py`, `live_agents.py` | Agent roles and tools; offline mode is in the first, Grok and OpenAI in the second |
| `payment.py`, `database.py` | Pay once; stock, prices, approved vendors, payments and rejections |
| `approvals.py` | Approve or reject a hold; VP and above only |
| `desk.py` | The queue and the inbox folder |
| `config.py` | Limits and settings, including how many invoices are checked at once |
| `run_log.py`, `cli.py`, `web.py`, `static/` | Logs, command line and web app |
