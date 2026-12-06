# Public coverage

Public checks are **bounded and periodic**. Each cycle has one total allowance
for public source attempts, shared by ordinary feeds and adaptive evidence. The
allowance is not a promise of complete coverage, and it is never increased by
running both paths.

When ordinary feeds and an adaptive watch are both due, each receives a reserved
share of that same allowance (for a two-attempt cycle: one each). An odd spare
follows the existing alternating priority. A path may use unused spare quota or
borrow a share the other path has explicitly finished without using; it cannot
take a due path's guaranteed share. With only one path enabled or due, that path
keeps the full existing allowance.

Only a real fetch attempt consumes quota. A source skipped because of cadence,
source-health cooldown, the shared Reddit limit, a transport gate, or a
positive-but-too-small remaining budget is examined and rotated past, but is not
charged as an attempt and does not record a failure.

## Deferral is not failure

When the remaining budget is too small to attempt a source safely, the source is
reported as deferred. Deferral does not refresh `last_fetch_at`, does not
increment the failure count, and does not write an HTTP-style `stale_reason`.
The same rule applies to ordinary feeds, adaptive watches, and maintenance
probes.

A deferred source may still carry its existing cached evidence, but only with
its true observation time. An expired structured announcement or forecast stays
stale: deferral never revives expired evidence or turns it into a healthy check.

## Adaptive rotation

Adaptive watches rotate their own due sources with a bounded per-watch cursor.
One busy watch therefore does not consume another watch's rotation position.
Legacy global cursor state is migrated to the current watch when first seen; no
source is deleted.

## Portal discovery and source leases

| Step | Implemented coverage |
|---|---|
| Search | `secretary_discovery_search` allows one sanitized public query per attested owned portal run. It skips the search if the context snapshot is invalid |
| Adoption | With discovery active, `secretary_adopt_source` checks the public URL against a receipt issued by the plugin within the owning profile's trust boundary. It makes one bounded source probe before granting a lease |
| Renewal | `secretary_review_sources` lists reviewable leases in pages of up to ten. Pass `next_cursor` as `cursor` until it is null. With discovery active in an owned run, `secretary_renew_source` re-reads a listed source and requires new dated evidence to extend its lease within the run budget |
| Lapse | Inferred leases stop qualifying at their deadline. Settings shows active and lapsed counts, including lapsed entries before any cleanup |
| Revival | A reviewable lapsed source can return after a successful fresh-evidence check in an owned run with discovery active. Owner-dismissed and owner-corrected leases are excluded from revival |
| Dismissal | `secretary_interest` uses an explicit private foreground owner request. A dismissal demotes an owner pin or lapses active inferred leases for an unpinned goal. The tool refuses ambiguous targets |

A question that only asks about an interest leaves a pin unchanged, as do
thanks, silence and a snooze. An explicit keep or dismissal request can be
phrased as a question.

**Journal boundary.** For `secretary_discovery_search`, the secretary's discovery
searches are journaled before dispatch. A synced pending receipt records the
query before the tool calls the search route. It does not prove the provider was
reached or returned results. The search provider receives the sanitized query.
Native `web_search` and `web_extract` may receive plugin provenance receipts
after a read. Native tool calls and the monitoring lane's separate adaptive
and maintenance search paths are outside the pre-dispatch journal guarantee.

Eligible adoption provenance is a search result (`search_result`), a link found
in fetched content (`found_in_content`), or a read of a leased source
(`leased_read`). An extract target is ineligible even when the returned content
links back to it, including when the two URLs differ only by percent-encoding
of unreserved characters. The plugin's provenance checks cannot certify a link
from the private share alone. The owner can still name the link as a source.
Native connector reads can contribute evidence to the current portal run.
Recurring lease reads require a supported public URL and collector. Arbitrary
connector resources are outside that lease coverage.

The read-only Discovery panel shows the mode, up to five pinned interest labels
with a remainder count, lease counts, lapsed source details and up to five
recent search receipts. A configured seed needs a successful read before it can
be reported healthy.

## Limits

These controls make coverage fairer within the unchanged budget, spend and
request caps. They do not provide universal, real-time or guaranteed coverage,
and they do not prove that a live source is fixed. Silence still means only that
nothing qualified within the checks that actually ran.
