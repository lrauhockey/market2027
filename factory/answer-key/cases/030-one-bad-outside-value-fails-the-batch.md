stage: build
source: 015-congress-mirror-strategy round-1/review-code.md, finding 2
check: manual

## Symptom
Free-text values from an outside source (filer-typed tickers) were passed in
one batch call to another provider, which rejects the whole request when one
value is invalid (Alpaca: HTTP 400 `invalid symbol: BRK-B`) instead of
omitting it. One bad value made every run fail, nothing was marked processed,
and the same value failed every later run, so the feature did nothing until
the input aged out. The story said values without data are skipped with a
reason.

## How to catch it
For every batch request built from outside values (symbols, ids, names), find
out, with the real provider read-only if needed, what it does with a value it
cannot accept: omit it, error the whole call, or partial reply. If it errors
the whole call, values must be checked against the provider's accepted form
before the call, and the rest skipped with the documented reason. Test with a
fake that raises on such a value: the bad row gets its skip reason, the valid
rows in the same batch still act, and a real provider failure still fails the
run.
