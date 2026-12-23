# tolls-evidence

Working data and evidence for the Spanish toll catalog: `pricing-candidates/`
(per-road catalogs, retained router journeys, terminal sweep) and `audit/`
(tariff sources, map extracts and checks).

It lives here and not on `main` because jsDelivr refuses packages over 50 MB
and serves `main` to the app. Never merge this branch into `main` or `main`
into it. The scripts are on `main`; see "Where the evidence lives" in
`TOLLS_RUNBOOK.md` there.
