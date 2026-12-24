# wikidebia-quote-resolver
 Experimental bilingual quote resolver for Wikidéb’IA

## Documentary matching: English ordinal spacing (unvalidated hypothesis)

HTML extraction may differ between `25th` and `25 th` (likewise `st`, `nd`, `rd`). If exact matching fails, consider a reversible display-only view inserting a space between a digit and an ordinal suffix at a word boundary. Map candidate offsets back to the original document; reject ambiguous or invalid boundaries. Never rewrite the quotation, replace its original fingerprint, or automatically approve a candidate. Require independent documentary review and regression tests (including fragmented spans and false positives) before implementation or activation. No evidence yet that this hypothesis caused the historical failures.

Historical prototype: [MIA Exchange #1](https://github.com/wikidebates/wikidebia-mia-exchange/pull/1). All six original failure IDs are tracked in the later campaign index (three staged-compatible, three located-pending). This note is not a production feature or a certification.
