# NMLS cache

One file per NMLS ID: `data/nmls/<id>.json`

```json
{"nmls_id": "399798", "official_name": "JPMorgan Chase Bank, N.A.", "company": null,
 "type": "company", "source": "manual", "checked_at": "2026-12-16"}
```

`type` is `company` or `individual`; for an individual, `company` is their sponsoring company.

When a file exists, its `official_name` becomes the canonical name for every lender, broker or loan
officer extracted with that NMLS ID, and any extracted name that doesn't match it goes on the
needs-review list.

These files are filled by hand from NMLS Consumer Access (nmlsconsumeraccess.org). The site sits behind
Cloudflare bot protection and refused automated requests, so the pipeline never queries it.
`python scripts/entities.py --missing` lists the IDs that still need a lookup, busiest first.
Without a file, the canonical name is the name most often extracted with that ID.
