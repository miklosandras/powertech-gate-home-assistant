# Changelog

## 0.9.17-beta.2 (diagnostic prerelease candidate)

- Identify OURANOS (UUID type 1, TUTK IOTC/RDT P2P) separately after the reporter of [#19](https://github.com/miklosandras/powertech-gate-home-assistant/issues/19#issuecomment-8042822270) confirmed type 1 and persistent AWS Shadow 404. The EyeOpen 3.6.1 connection factory confirms a different transport.
- Skip unambiguous OURANOS discovery records without an AWS endpoint, before certificate or MQTT setup. When no eligible AWS device remains, show a specific localized unsupported-transport message. Mixed accounts can still set up compatible candidates.
- Preserve the existing passive validation path for ambiguous and endpoint-bearing records, and keep configured AWS runtime and movement/PIN safeguards unchanged.
- Document the SDK, authentication, and safety prerequisites for a future separate P2P implementation in [OURANOS_TRANSPORT.md](OURANOS_TRANSPORT.md). No TUTK binaries, dependencies, gate control, or live P2P support are included.

## 0.9.17-beta.1 (diagnostic prerelease candidate)

Investigate the persistent default-shadow 404 reported for PS19001 / P4.0 (#19).
This is not a confirmed compatibility fix.

- Log the normalized, allow-listed backend UUID type and communication transport in discovery and selected-candidate diagnostics. The mapping is based on offline inspection of EyeOpen Android V3.5.3 (not the reporter's V3.6.1).
- Skip automatic AWS provisioning for explicitly Bluetooth-only or Tuya device records without an AWS endpoint. Missing, unknown, conflicting or endpoint-bearing records retain the existing passive validation path.
- Preserve the existing AWS Thing UUID, MQTT topics, shadow/PIN validation, movement commands and already-configured runtime behavior.
- Add offline regression coverage for numeric and string type codes, aliases, untrusted metadata, shared-device records and supported model discovery.
- Pin the CI-only Bluetooth fixture dependency to the previously successful habluetooth version; runtime dependencies are unchanged.

No hardware or live cloud testing was performed for this change. A successful read of the required shadow fields is still required before automatic gate control can be enabled.

## 0.9.16

Promote the 0.9.16-rc.1 integration code unchanged except for version and documentation. The maintainer reported that the release candidate worked well in their own Home Assistant installation. This is a limited real-world acceptance report, not a comprehensive hardware, cloud or safety certification.

- Add conservative whole-gate state reporting for PS19001 with UART 1, independent of the selected cover access mode (contributions from #7 and #8).
- Validate position, status, PIN and acknowledgement metadata; invalidate stale closure evidence on disconnect/reconnect, malformed or adverse feedback. Early status replies are applied only after successful local publish.
- Improve private diagnostic logging, device metadata and periodic shadow refresh recovery.
- Stage newly provisioned certificate/key pairs separately; preserve existing files until validation and activation, wait for MQTT connection and both shadow response subscriptions (bounded to 15 seconds), and attempt rollback on failed activation. Keep both pairs when configuration save, restoration or runtime readiness is uncertain.
- Expand offline integration and lifecycle tests across Home Assistant 2026.3.0, 2026.10.2 and 2026.12.2.

**Testing and recovery:** Make a private, recoverable Home Assistant backup before installing or reconfiguring. Check existing entities and read-only state feedback first. Do not rely on the gate state sensor as a safety or security contact: off represents controller/cloud-derived closure evidence, on represents not closed, and unknown/unavailable never establishes closure. Delayed unmarked protocol replies may still be ambiguous; independent verification across devices, STOP/reversal behavior, live cloud credential rotation and abrupt process termination recovery remain incomplete. Do not delete retained credential pairs or revoke certificates as a recovery shortcut. Restore a known-good backup with Home Assistant's supported restore process if needed; cloud-side authorization may still require owner/vendor assistance.

## 0.9.15
- Fix Home Assistant startup waiting on the indefinitely running periodic shadow refresh task (fixes #2).
- Register periodic shadow refresh as a config-entry-owned background task, with Home Assistant managing its lifecycle during unload.
- Add offline regression tests for task creation and successful/failed unload paths.
- No change to gate movement commands, MQTT topics, PIN verification, or safety checks.

## 0.9.14
- Add PS17066 and PS17066C to the pedestrian-capable model registry.
- This enables the Pedestrian gate entity for PS17066-family controllers after reconfiguration refreshes the stored capability flag.
- Community diagnostics confirmed backend model `PS17066`, runtime model `PS17066C`, UART version 1, successful protocol/PIN validation, and pedestrian support in the official EyeOpen app.
- No MQTT topic, parser, movement command, or safety-validation behavior is changed.

## 0.9.13
- Handle Home Assistant startup failures according to config-entry lifecycle expectations.
- Raise `ConfigEntryNotReady` for temporary AWS IoT/network connection failures so Home Assistant retries automatically.
- Raise `ConfigEntryError` when configured TLS certificate, private key, or CA material is missing, unreadable, invalid, or rejected.
- Stop the MQTT client if startup partially succeeds but platform forwarding fails.
- This release is focused on HACS review compliance and does not change gate protocol behavior.

## 0.9.12
- Make the 30-second passive EyeOpen observation resilient to MQTT disconnects.
- Preserve `wbt01Tx` and `position` message counters across reconnects.
- Re-subscribe automatically through the normal Paho `on_connect` flow after reconnection.
- Reduce reconnect backoff during setup validation and add a bounded reconnect fallback while the observation window is active.
- Add privacy-safe disconnect/reconnect counters and reason-code diagnostics.
- Keep the test fully passive: no `RS`, OPEN, CLOSE, STOP, PED or other gate command is sent.
- Keep `DEV INFO` / `DEV STATUS` and PIN-related safety validation unchanged.

## 0.9.11
- Add a 30-second passive MQTT observation window during candidate validation.
- Disable the active `RS` diagnostic request for this test.
- Observe only the already-authorized `wbt01Tx` and `position` topics plus normal shadow topics.
- Count observed messages without logging raw payloads in the new passive diagnostic lines.
- Intended test: start setup, then operate the same gate once from the official EyeOpen app during the observation window.
- Keep all existing protocol and safety validation unchanged.

## 0.9.10
- Add a single read-only `RS` system-status diagnostic after the default AWS IoT shadow has returned `404`.
- Match the official EyeOpen WBT01 command format: `c=RS;src=<source_id>` on `<thing>/wbt01Rx`, with the response expected on `<thing>/wbt01Tx`.
- Record only whether an `ACK RS:` response was received, whether its hexadecimal status format is valid, and the byte count; the raw status payload is not logged by the new diagnostic.
- Do not use an `ACK RS` response to bypass `DEV INFO` / `DEV STATUS` protocol validation or PIN verification.
- No OPEN, CLOSE, STOP, PED or other movement command is sent by this diagnostic.
- Retain the stable MQTT subscription behavior restored in 0.9.9.

## 0.9.9
- Remove the broad MQTT wildcard subscriptions introduced in 0.9.8 after community testing showed they could disrupt the AWS IoT session before normal shadow validation completed.
- Restore the known-good 0.9.7 MQTT subscription behavior.
- Add privacy-safe diagnostics comparing the user-certificate AWS IoT endpoint with the endpoint hard-coded by the official EyeOpen WBT01 client.
- Log only boolean comparison results and the AWS region label; raw endpoints, certificates and credentials are not logged.
- Keep certificate provisioning, policy attachment, Thing UUID selection and `DEV INFO` / `DEV STATUS` safety validation unchanged.
- Diagnostic release for investigating persistent default-shadow `404` responses on some PS20088 accounts.

## 0.9.8
- Add passive MQTT topic diagnostics for devices whose default AWS IoT shadow consistently returns `404`.
- Subscribe to the existing thing-scoped MQTT namespace and named-shadow update namespace without sending gate movement commands.
- Record only topic categories, counts, SUBACK results, and short non-reversible fingerprints for unknown topic suffixes.
- Never log payloads from newly observed topics; command-ack payload logging is also removed.
- Keep `DEV INFO` / `DEV STATUS` shadow validation unchanged. Passive topic activity does not enable gate control by itself.
- Diagnostic release intended to determine whether affected controllers report state outside the default AWS IoT shadow.

## 0.9.7
- Add privacy-safe discovery diagnostics for possible alternate AWS IoT Thing identifiers.
- Fingerprint only a conservative allow-list of identifier-like backend fields such as Thing/client/device IDs; raw values are never logged.
- Log whether each candidate identifier fingerprint matches the UUID currently used as the AWS Thing name.
- Include the same privacy-safe checks for nested `devies_info` records used by shared devices.
- Keep the current UUID-based Thing selection and all gate-control safety validation unchanged.
- Diagnostic release for investigating PS20088 accounts where MQTT connects successfully but the default shadow GET returns HTTP-style AWS code 404.

## 0.9.6
- Wait for AWS IoT subscription acknowledgements for both shadow GET response topics before sending the initial shadow request.
- Retry unanswered shadow GET requests within the existing 12-second passive validation window.
- Add privacy-safe logging for MQTT subscription requests, SUBACK outcomes, shadow GET attempts and validation timeouts.
- Preserve all existing gate movement commands, PIN handling and post-provisioning safety validation.
- Diagnostic/reliability release: does not guarantee compatibility for devices that never expose the required DEV INFO / DEV STATUS shadow fields.

## Previous releases
See the repository history for earlier release notes.
