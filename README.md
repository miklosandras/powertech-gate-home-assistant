# Powertech Gate (EyeOpen) for Home Assistant

Unofficial Home Assistant custom integration for compatible Powertech / EyeOpen
AWS IoT gate controllers.

> This project is community-developed and is not affiliated with or endorsed by
> Powertech Automation.

## Installation

**Recommended: HACS (Home Assistant Community Store).** Powertech Gate is
included in the [HACS default repository catalog](https://github.com/hacs/default/pull/10410).
There is no need to add a custom repository.

[**Open Powertech Gate in HACS**](https://my.home-assistant.io/redirect/hacs_repository/?owner=miklosandras&repository=powertech-gate-home-assistant)

### Requirements

- Home Assistant 2026.3 or newer
- HACS installed and configured for the recommended installation method
  ([HACS setup guide](https://www.hacs.xyz/docs/use/download/download/))
- A compatible Powertech/EyeOpen account/device, or existing AWS IoT
  certificate credentials for manual setup
- Internet access from Home Assistant and the gate controller for the AWS IoT
  cloud path

### Install with HACS

1. Open **HACS** from the Home Assistant sidebar.
2. Search for **Powertech Gate (EyeOpen)**, or use the HACS link above.
3. Open the integration and select **Download**. Choose the latest stable version.
4. Restart Home Assistant.
5. Go to **Settings → Devices & services → Add integration**.
6. Search for **Powertech Gate (EyeOpen)** and follow the
   [configuration instructions](#configuration).

If the integration is not listed, clear the HACS search filters and allow the
default repository list to refresh. See the [HACS dashboard guide](https://www.hacs.xyz/docs/use/repositories/dashboard/)
for help.

### Updating an existing HACS installation

HACS provides updates for this integration. Back up Home Assistant before updating,
install the available stable update through HACS or **Settings → System → Updates**,
and restart Home Assistant. An existing installation that was originally added as
a custom repository uses the same repository and integration domain; no removal,
reinstallation or new configuration entry is needed just because the repository
is now in the default catalog. Reconfigure only if required by a capability change
or credential issue.

### Manual installation (advanced fallback)

If HACS is unavailable, download the source archive of the
[latest stable release](https://github.com/miklosandras/powertech-gate-home-assistant/releases/latest).
Extract and copy the `custom_components/powertech_gate` directory to
`/config/custom_components/powertech_gate`. Restart Home Assistant, then add the
integration via **Settings → Devices & services → Add integration**.
Manual installations must be updated manually.

## 0.9.16

The release candidate received positive maintainer feedback in a real Home Assistant
installation. The stable release promotes the same integration code, with version
and documentation changes only. See [the changelog](CHANGELOG.md) and
[PS19001 feedback notes](PS19001_FEEDBACK.md) for limitations and recovery.
Make a private Home Assistant backup before updating or reconfiguring.
The whole-gate binary sensor is controller/cloud-derived, not an independent
safety/security contact. Unknown or unavailable does not confirm closure.

## Features

- UI-based setup
- Automatic onboarding with a Powertech/EyeOpen account
- Support for gates shared to another EyeOpen account (for example a Manager/shared account)
- Six-digit gate PIN verification compatible with EyeOpen's WBT PIN check
- Powertech password and gate PIN are used only during setup/reconfigure and are not stored
- Automatic AWS IoT client certificate provisioning and policy attachment
- Read-only protocol validation before automatic gate control is enabled
- Main gate: open, close and stop
- Pedestrian/partial gate on confirmed/known-capable models
- Live gate position
- Automatic unavailable/reconnect handling
- IP address and Wi-Fi MAC diagnostic entities
- Home Assistant diagnostics with sensitive fields redacted
- Hungarian and English translations
- Manual AWS certificate setup as an advanced fallback

## Compatibility

Automatic discovery is capability-based rather than tied to the literal
`WBT01` name.

A Powertech account device first becomes a candidate when it has a stable UUID.
An `iot_endpoint` field in the initial device-list record is optional: during
automatic onboarding, certificate provisioning returns the authoritative AWS
IoT endpoint. Devices are still subject to passive protocol validation.

Starting with 0.9.17-beta.1, the integration recognizes explicitly Bluetooth-only
(`uuid_type=6` / `WBT01_ONLY_BT`) and Tuya (`7`, `8`, `9` / `TUYA`) records
without an AWS endpoint and excludes them from AWS automatic setup. Beta.2
also recognizes `1` / `OURANOS` as `ouranos_p2p` (TUTK IOTC/RDT) and excludes
unambiguous records with no AWS endpoint, including the reported PS19001 / P4.0
in [issue #19](https://github.com/miklosandras/powertech-gate-home-assistant/issues/19).
If no eligible AWS candidate remains and OURANOS was found, setup reports that
OURANOS is not yet supported without creating AWS credentials. Unknown, missing,
conflicting or endpoint-bearing records still use the existing validation flow.
The known `5` / `WBT01` type indicates AWS transport, not verified gate
compatibility. See [OURANOS transport investigation](OURANOS_TRANSPORT.md).

For directly owned devices, the UUID is returned on the device record.
For shared devices, Powertech may return a share wrapper and place the actual
device record inside the vendor field named `devies_info`. Version 0.9.1 and
newer understands this nested shared-device format.

After provisioning, the integration performs a read-only AWS IoT shadow GET.
Automatic gate control is enabled only when the device returns both
`DEV INFO` and `DEV STATUS`.

No OPEN/CLOSE/STOP/PED command is sent during compatibility validation.

### Supported models

The following table separates the reference hardware from community-reported
support. A check mark means that the feature has been reported working; it
does not certify every firmware or hardware variant. A dash means the feature
has not been separately confirmed, not that it is unsupported.

| Backend model | Runtime model | Main gate | Stop | Position | Pedestrian | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| PS20088 | PS20088D | ✅ | ✅ | ✅ | ✅ | Reference hardware |
| PS17066 | PS17066C | ✅ | ✅ | — | ✅ | [Issue #1](https://github.com/miklosandras/powertech-gate-home-assistant/issues/1), [issue #2](https://github.com/miklosandras/powertech-gate-home-assistant/issues/2) |
| PS19001 | PS19001 | ✅ | — | Raw travel (UART 1) | ✅ | [PR #7](https://github.com/miklosandras/powertech-gate-home-assistant/pull/7), [PR #8](https://github.com/miklosandras/powertech-gate-home-assistant/pull/8) |

- **PS20088 / PS20088D:** the confirmed reference device reported
  `DEV INFO: P190U,PS20088D,V02`.
- **PS17066 / PS17066C:** community diagnostics reported
  `DEV INFO: P500BU,PS17066C,V05`, firmware `2.0`, UART `1`, successful
  protocol/PIN validation and pedestrian support in EyeOpen. Main-gate
  open/stop/close were confirmed in issue #1. After 0.9.14, the tester
  [confirmed the requested pedestrian open/close and entity state tests worked](https://github.com/miklosandras/powertech-gate-home-assistant/issues/1#issuecomment-6335448409).
  The same reporter [confirmed the startup fix in 0.9.15](https://github.com/miklosandras/powertech-gate-home-assistant/issues/2#issuecomment-6401945791).
  Live position accuracy was not separately confirmed.
- **PS19001 / UART 1:** community reports establish pedestrian opening/closing
  and full opening, and the development feedback logic was tested with paired
  transmitters and automatic closure. The model recognition and feedback
  improvements are included in 0.9.16. Position is a single raw controller
  travel value, not separate leaf positions. STOP and interrupted/reversed
  cycles remain unverified. See [PS19001 feedback notes](PS19001_FEEDBACK.md).

### Additional known models

- `PS20040` / `PS20040D` are recognized as pedestrian-capable in the model registry.
- Community diagnostics show that the Powertech backend may report `PS20040`
  during account setup while the runtime device identifies itself as
  `PS20040D` (for example `A510,PS20040D,V08`).
- Version 0.9.2 treats both identifiers as the same pedestrian-capable family.
- This family has been reported by the community as a PSA500-class controller.
  Broader community verification is still ongoing.

### Refreshing model capabilities

For an existing entry that does not expose a supported pedestrian cover, update
the integration, restart Home Assistant and run **Reconfigure** to refresh the
stored `pedestrian_supported` flag. Back up Home Assistant before reconfiguration.
Pedestrian closing uses the existing `FULL CLOSE` behavior.

### Experimental models

Other Powertech devices that expose the same AWS/WBT shadow schema may pass
read-only validation and be added as experimental main-gate devices.
Optional capabilities are not enabled until their behavior is verified.

## Configuration

### Recommended: Powertech/EyeOpen account

1. Add **Powertech Gate (EyeOpen)**.
2. Choose automatic account setup.
3. Enter the Powertech/EyeOpen username and password.
4. Select a gate if multiple candidates are returned.
5. The integration provisions its own AWS IoT certificate.
6. A read-only shadow validation checks the Powertech gate protocol.
7. Enter the gate's six-digit PIN when requested.
8. The integration verifies the PIN against the current WBT shadow and then discards it.
9. The Home Assistant device/entities are created.

The account may own the gate directly or receive it through EyeOpen sharing.
Shared/Manager accounts are supported when the vendor returns the gate in the
`share_devices` bucket with its device metadata in `devies_info`.

The account password, gate PIN, temporary backend access token and refresh
token are not retained by the integration after onboarding.

### Manual AWS setup

Manual setup is intended for advanced users who already have a valid AWS IoT
client certificate/private key and know the Powertech Thing ID and command
source ID.

## Entities

A confirmed PS20088-family device exposes:

- **Gate** cover
- **Pedestrian gate** cover
- **IP address** diagnostic sensor (disabled by default for new entities)
- **Wi-Fi MAC** diagnostic sensor (disabled by default for new entities)

Known pedestrian-capable PS20040/PS20040D and PS17066/PS17066C devices should
also expose the **Pedestrian gate** cover after updating and running
**Reconfigure** so the stored capability flags are refreshed.

PS19001 with UART 1 also exposes **Gate state**, independent of the two access
mode covers. Off indicates fresh controller-derived closure evidence; on means
not closed, and unknown/unavailable is not confirmation of closure. Do not rely
on it for safety or security decisions. See [PS19001 feedback notes](PS19001_FEEDBACK.md).

The device registry also receives runtime metadata such as model and firmware
after the AWS IoT shadow is received.

## Data updates

The integration uses AWS IoT MQTT push updates for gate state and live
position. It also performs periodic shadow refreshes.

If the MQTT connection is lost, the entities become unavailable. When
connectivity returns, the integration reconnects automatically and the
entities recover without restarting Home Assistant.

Pedestrian opening uses `PED OPEN`. Closing a pedestrian/partial opening uses
the normal `FULL CLOSE` command, matching the official EyeOpen Android app.
Explicit command ACKs are also used where available so Home Assistant does
not have to wait for the next periodic shadow refresh.

## Reconfigure

Use Home Assistant's **Reconfigure** action to sign in again, verify the gate
PIN and provision a fresh AWS IoT client certificate for the configured gate.

After a model-capability update, running **Reconfigure** is also required to
refresh stored capability flags such as `pedestrian_supported`. Otherwise,
reconfiguration is not required merely to update the integration.

New credentials are staged separately from the existing files. After passive
validation and any required PIN check, activation waits up to 15 seconds for
MQTT connection and shadow response subscriptions (unless the entry is disabled).
A failed activation attempts to restore the previous configuration; both pairs
are retained when the save, restoration or runtime readiness is uncertain.
A slow broker can therefore trigger rollback. Make a private, recoverable backup
before reconfiguration. Do not delete retained pairs or revoke cloud certificates
as a recovery shortcut. Local restoration does not guarantee cloud authorization.
See the [changelog](CHANGELOG.md) for recovery limitations.

## Diagnostics

Home Assistant diagnostics are supported. Sensitive identifiers, credential
paths and network details are redacted. The diagnostic output may retain
non-secret capability flags such as whether PIN verification succeeded.

Do not publish:

- Powertech/EyeOpen passwords
- gate PIN codes
- access or refresh tokens
- AWS IoT private keys
- AWS IoT client certificates
- Android keystores
- unredacted Home Assistant backups

## Troubleshooting

### Device is not listed during setup

Enable debug logging and look for privacy-safe lines containing:

```text
Powertech discovery
```

A candidate needs a stable UUID; `iot_endpoint` is optional in the initial
device-list response starting in version 0.9.4. The AWS IoT endpoint is still
required at certificate provisioning. On shared accounts, the integration also
looks inside the nested `devies_info` object returned in `share_devices`.

### Pedestrian gate is missing after an update

Run **Reconfigure** for the integration. The pedestrian capability is stored in
the config entry during setup/reconfigure, so existing entries need to be
refreshed after a model is added to the capability registry.

### Candidate is rejected

Look for:

```text
Powertech candidate validation
Powertech shadow request rejected; code=...
```

In v0.9.5+, the second message logs only the numeric AWS rejection code, or
`None` when no valid numeric code was returned. For example, a 403 can indicate
an access-policy problem and a 404 can indicate a missing or unavailable shadow;
these are diagnostic clues, not confirmed causes for any specific device.

For persistent 404 reports (including PS19001 / P4.0, issue #19), also check
`uuid_type` and `uuid_transport` in the privacy-safe discovery or selected
candidate log lines. The reporter of #19 confirmed UUID type 1; offline
inspection of EyeOpen Android V3.6.1 shows that OURANOS selects a TUTK P2P
connection instead of WBT01 AWS. Beta.2 detects this case before provisioning.
It is not a P2P implementation or hardware compatibility confirmation. A cloud
status label in the app might be cached; it is not proof of a fresh state read.

Automatic control requires both `DEV INFO` and `DEV STATUS` from the AWS IoT
shadow. Do not bypass passive validation to enable gate movement. If reporting
an issue, share only the relevant sanitized Powertech log lines, not an entire
Home Assistant log that may contain secrets from other integrations.

### Gate becomes unavailable

Check the Home Assistant log for the MQTT disconnect reason. The integration
should automatically reconnect when AWS IoT connectivity returns.

### Reporting a new model

Use the **New model compatibility** GitHub issue template and provide only the
privacy-safe discovery/validation metadata.

## Privacy and security

See `SECURITY.md`.

## Vendor protocol note

Automatic account onboarding reproduces the behavior of the official
Powertech/EyeOpen Android client, including use of a static OAuth application
authorization value embedded in that public mobile client. It is not a
per-user password or token. Vendor-side API or authentication changes may
therefore break automatic onboarding without notice.

## Trademark notice

Powertech and EyeOpen names may be trademarks of their respective owners.
They are used here only to identify compatible products/services. This
repository intentionally does not redistribute vendor logo artwork.

## AWS shadow diagnostics (0.9.6)

On MQTT connection, the integration now waits for AWS IoT to acknowledge the
`shadow/get/accepted` and `shadow/get/rejected` subscriptions before requesting
the shadow. During initial setup it retries unanswered requests within the
existing 12-second validation window.

For setup failures, enable the `custom_components.powertech_gate` DEBUG logger.
Look for `subscription acknowledged`, `shadow GET queued` and
`shadow validation timed out` messages. Logs include only topic *categories*,
boolean status flags and counters; do not post unredacted logs from other
integrations. The release does **not** bypass protocol validation or send
gate movement commands during setup.

## Development status

`0.9.6` waits for shadow-response SUBACKs, retries unanswered shadow GETs
within the existing validation window, and logs privacy-safe connection
statistics for further community testing.

`0.9.5` adds safe error-code logging when AWS IoT shadow requests are rejected;
this is a diagnostic release, not yet a fix for the underlying shadow rejection.

`0.9.4` allows account device discovery when the initial device-list record
has a stable UUID but no `iot_endpoint`. Automatic onboarding still obtains
its authoritative endpoint at certificate provisioning. Community testing
confirmed that 0.9.4 resolves the original discovery issue for PS20088,
although shadow validation still needs investigation.

Version 0.9.3 fixed Pedestrian gate closing to match the official EyeOpen
Android app: `PED OPEN` opens pedestrian mode and `FULL CLOSE` closes it.

Version 0.9.2 fixed pedestrian-capability detection for PS20040/PS20040D, and
version 0.9.1 added support for EyeOpen shared/Manager accounts.

The PS20088/PS20088D reference hardware remains the fully verified model family
for account onboarding, PIN verification, provisioning, shadow validation,
open, close, stop, pedestrian control, live position, unavailable state and
automatic reconnect.

## License

See `LICENSE`.
