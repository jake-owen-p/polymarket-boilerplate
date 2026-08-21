In the '## What's here' file-tree code block, insert these six lines immediately AFTER the existing three-line `strategy_example.py` entry and BEFORE the `.env.example` line:

  strategy_tennis_guard.py
                the same quoter bound to ONE live tennis match — reads live
                match state (break point, tiebreak, retirement/walkover/
                completed) from a third-party feed and STANDS ASIDE at
                event-adjacent or terminal moments; observe-only, dry-run
                by default

Exact resulting block:
```
src/
  client.py     venue adapter: auth, orders (post-only), books, balance,
                rewards/earnings, server heartbeat dead-man switch
  paper.py      PaperClient — same interface, no real orders; simulates
                resting quotes against the live book
  deadman.py    the three-layer kill-switch pattern (server heartbeat,
                watchdog, in-process cleanup)
  strategy_example.py
                a two-sided reward-band quoter for ONE market, dry-run by
                default — the "hello world" of Polymarket market making
  strategy_tennis_guard.py
                the same quoter bound to ONE live tennis match — reads live
                match state (break point, tiebreak, retirement/walkover/
                completed) from a third-party feed and STANDS ASIDE at
                event-adjacent or terminal moments; observe-only, dry-run
                by default
.env.example    template for your secrets
SECURITY.md     read this before running with real funds
```