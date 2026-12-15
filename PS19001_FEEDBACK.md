# PS19001 observed status feedback

PS19001 physical buttons, paired transmitters and automatic closure do not
consistently publish position events. Its AWS shadow can also stay unchanged
through movement. Polling the controller's legacy `READ STATUS` response
supplies controller-reported feedback independent of a Home Assistant
command acknowledgement, not an independent physical contact sensor.

## Scope and timing

Only PS19001 reporting UART 1 receives background status requests. Other
models receive no new commands. The entry owns the background task, so startup
does not wait for it, and unloading cancels it.

Polling runs every 10 seconds at idle and every 2 seconds during detected
activity for up to 90 seconds. A new opening or closing phase restarts that
window. A request waits at most 8 seconds before backing off to 20, 40, then
60 seconds. There is at most one request awaiting a reply. The poller sends
only `READ STATUS`; movement commands and controller settings are unchanged.

Feedback older than 60 seconds makes the covers, travel sensor and whole-gateway
binary sensor unavailable. An entry-owned expiry timer notifies listeners just
after the freshness boundary, independently of poll backoff (subject to event
loop scheduling). Retained or malformed replies are not fresh evidence.
Shadows continue updating metadata but cannot overwrite observed live state.
A disconnect or loss of validated model/UART scope invalidates cached physical
feedback; returning to the supported scope requires a fresh observation. After
expiry, ambiguous observations cannot reuse the previous access mode.
An independent position event clears old direction. A zero travel value alone
does not confirm closure: both mode covers and the whole-gateway sensor report
unknown until a fresh CLOSED status (raw position 0–5) establishes closure.
A zero event consistent with a still-fresh CLOSED observation preserves that
observation without renewing its expiry time. Positive position feedback
invalidates closure. Command acknowledgements alone do not establish physical
closure. Unconfirmed fresh feedback remains eligible for the existing bounded
fast polling window; timeouts and backoff are unchanged.

## Access modes and physical state

These two covers represent car and pedestrian access modes, not individual
left and right leaves:

| Observed feedback | Car cover | Pedestrian cover |
| --- | --- | --- |
| CLOSED with raw position 0–5 | closed | closed |
| SINGLE STOPPED with position above 5 | closed | open |
| OPEN or OPENED with position 95–100 | open | closed |
| Movement without an identified mode | unknown | unknown |
| Closing after an identified mode | active mode closing | other mode closed |
| Zero position without fresh CLOSED status | unknown | unknown |
| Stale or disconnected | unavailable | unavailable |

A closed car-mode cover does not mean the whole gateway is physically shut.
Use the **Gate state** binary sensor for that distinction. It is enabled by
default for PS19001 / UART 1, including delayed UART metadata after startup.
It uses the opening device class: **Open** (`on`) means the gateway is not
closed, including pedestrian opening, full opening and motion before the mode
is known. **Closed** (`off`) confirms closure from fresh controller feedback.
It is **unknown** for zero-position-only feedback without a fresh CLOSED
status and becomes **unavailable** on disconnection or expired feedback.

Treat only an explicit **off** state as the integration's reported closure;
unknown or unavailable is not confirmation of closure. Do not rely on this
sensor as a safety or security contact. It uses the same cloud feedback,
polling delay and freshness bounds as the covers, rather than a new contact
sensor. During motion, Open means not fully closed.

The fork-only b10 prototype used the opposite polarity (on = closed). Any
condition targeting that prototype must be updated when upgrading to b11.
Its internal unique ID is retained for registry continuity; the default display
name for new installations is Gate state.

The existing `physical_gate_closed` cover attribute is preserved and is unknown
when feedback is stale. Cover attributes also expose `representation`,
`opening_mode`, `physical_gate_state`, `controller_status`, `status_position`
and `feedback_source`.

The controller's PED prefix occurs during both types of movement and does not
identify the active mode. Classification uses stationary feedback. A short
opening may reach its stationary state before the next idle poll. Interrupted
or unusual cycles need further physical validation; no leaf positions are
inferred from the single controller travel value.

IP address and Wi-Fi MAC diagnostic entities are disabled by default. They can
be enabled in the entity registry when needed; existing user preferences are
preserved. The controller position sensor remains enabled by default.

The diagnostic position sensor reports that raw travel value, not a normalized
per-leaf percentage. Entity IDs of existing covers are preserved. The combined branch includes the
model-support change from PR #7, recognizing
PS19001 as pedestrian-capable in account discovery. Existing entries with a
stored pedestrian-supported value of false do not automatically gain a new
cover. Use the normal validated reconfiguration flow if needed; no entry
migration or bypass of protocol/PIN validation is introduced.

## Validation

Offline tests replay sanitized physical-button full and pedestrian cycles
through production API and cover code, interleaving stale shadows. They also
cover invalid/retained feedback, endpoint tolerance, freshness, model isolation,
request gating, timeout backoff, cancellation, background task ownership,
model/UART scope transitions, diagnostic redaction and stale export handling.
Fixtures contain no account, controller or network identifiers.

The diagnostic export redacts configured labels and raw device-info data while
retaining model, firmware, poll counters and the feedback state (fresh, stale,
unavailable or not applicable). Model and firmware values are included only
when they match a bounded identifier format; unknown configuration fields
are omitted. Stale or unavailable access-mode feedback is not presented as a
current position or opening mode.

On a PS19001 with module firmware P3.6 / UART 1, the development build's same
status and cover logic was tested with paired wireless transmitters:

- Pedestrian: SINGLE STOPPED at 25 selected pedestrian mode; CLOSING at 22
  and 2 retained it; CLOSED at 0 closed both mode covers after automatic closure.
- Both leaves: initial position 40 and OPENING at 65/87 left the mode unknown;
  OPENED at 100 selected car mode; CLOSING at 84/47/23/0 retained it until
  CLOSED at 0 closed both covers.

The clean PR removes experimental capture services and alternative protocol
probes. Its offline tests are separate from the physical testing of the prior
development build. No new physical movement was initiated for PR preparation.

Synthetic regressions cover contradictory zero-position and non-closed status,
repeated zero events, reconnect, recovery with CLOSED status and expiry of
previous closure evidence. After a new independent position event, connection
loss or loss of validated model/UART scope, a successful local read-only status
request is required before another status can establish current physical state.
Before that next read, a status reply cannot replace newer position evidence;
if it contradicts an existing closure confirmation, that confirmation is discarded.
MQTT messages marked as duplicates cannot establish or refresh closure, and
duplicate adverse feedback can still revoke it. Replies received while
disconnected cannot establish physical state. Valid non-duplicate status replies
may count as polling responses without confirming physical state.

This is a conservative local observation boundary, not request/response
correlation: the protocol has no verified sequence, event timestamp or echoed
request ID. An unmarked delayed reply received after a new read may still be
out of order. The maintainer reported that 0.9.16-rc.1 worked well in their installation.
That report does not establish independent validation of STOP behavior,
interrupted and reversed cycles, or the actual ordering of zero-position
events versus CLOSED status across devices. Verify entity availability, naming
and automation conditions in your own Home Assistant installation. Offline
fixtures and CI are not independent physical safety certification.
