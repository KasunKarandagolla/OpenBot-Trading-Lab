# Provider semantics reviewed on 15 December 2026

Public documentation only; no live exchange endpoint called and no retroactive market observations added.

- [USDⓈ-M funding information](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#get-funding-rate-info): describes adjustments to cap/floor/interval, returns interval hours, and shares a 500 requests/5-minute/IP limit with funding history. Omission is not evidence of a particular contract interval without a separately established default.
- [Mark Price](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#mark-price): labels `lastFundingRate` the latest rate, and exposes `interestRate`, `nextFundingTime` and `time`. The exact upcoming-estimate vs previously settled meaning is not resolved by that wording. Keep the fields separate from the realized history and verify live semantics before stronger interpretation.
- [Open Interest Statistics](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data#open-interest-statistics): defines quantity and value fields separately and describes `timestamp` as period-end time. Verify quantity denomination and cadence for the actual instrument and captured response; aggregate OI cannot establish participant side.

Same-interval raw funding comparisons are descriptive; caps/floors, formula and baseline can still differ. `verified_default_interval_hours` is explicit and optional, never derived from a settlement timestamp. No neutral-positioning claim is made from a rate tick or `interestRate` comparison.
