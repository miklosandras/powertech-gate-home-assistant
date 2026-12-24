# OURANOS transport investigation (issue #19)

## Evidence and scope

The PS19001 / P4.0 reporter confirmed backend UUID type 1 and ten rejected
default AWS Shadow requests (404) in 0.9.17-beta.1. The account discovery
record had no AWS endpoint. See [the redacted test result](https://github.com/miklosandras/powertech-gate-home-assistant/issues/19#issuecomment-8042822270).

Offline inspection of the reporter's EyeOpen Android version V3.6.1 (and the
previous V3.5.3 mapping) shows that the model name does not select the transport.
The vendor's `BasicDevice.setUuidType` normalizes type 1 to OURANOS.
In V3.6.1 `ConnectionFactory.createNetConnection` selects `PKRdtConnection`
for OURANOS and `Wbt01Connection` for WBT01 (type 5). The OURANOS connection
uses ThroughTek IOTC/RDT. This is a strong explanation of issue #19, not
verification of a live OURANOS session. A displayed status over mobile data
might be cached.

Beta.2 recognizes the type as `ouranos_p2p`; unambiguous records without an
AWS endpoint are skipped before provisioning. If no eligible AWS candidate
remains, the account flow reports unsupported OURANOS. Mixed accounts retain
eligible AWS candidates and already-configured runtime is unchanged. Ambiguous
or endpoint-bearing records remain on the existing passive AWS validation
path; this conservative rule avoids excluding a potentially migrated WBT
device based on conflicting metadata. It does not enable movement.

## SDK feasibility and prerequisites

The Android app contains native IOTC/RDT libraries for ARM Android, not a Linux
Home Assistant SDK. Do not copy, redistribute, or execute those APK binaries
as part of this project. A supported Linux client SDK, suitable for both
amd64 and aarch64, and the applicable integration and redistribution permissions
must be obtained from ThroughTek and/or Powertech. Neither availability for
this specific legacy gate nor permission to redistribute has been verified.

- [ThroughTek developer SDK portal information](https://www.throughtek.com/php2shell-vulnerabilities/)
- [ThroughTek support contact](https://www.throughtek.com/contact-us/)
- [ThroughTek Kalay security mechanisms](https://www.throughtek.com/kalay-platform-security-mechanism/)
- [ThroughTek November 2026 SDK security advisory](https://www.throughtek.com/2026/12/02/kalay-p2p-sdk-cve-2026-38698-38699/)

The vendor recommends SDK v4.3.9.1 in the November 2026 advisory and directs legacy
3.x users to technical support. Legacy RDT and device authentication require
specific security review. Do not assume compatibility, reuse embedded vendor
credentials, bypass authentication, downgrade encryption, or use an unverified
third-party native library. Ask the vendor whether authenticated, encrypted
IOTC/RDT compatibility with the deployed P4.0 controller is supported.

## Proposed implementation, only after those prerequisites

1. Keep account discovery independent from transport selection. Maintain the
   current AWS client and config entries intact. An explicit OURANOS route
   must never provision AWS certificates.
2. Run an optional supported SDK adapter in a separately managed process
   (isolation from Home Assistant's event loop and native crashes), with explicit
   authentication, bounded connection/read deadlines, and deterministic cleanup.
   A failed or unsupported connection must be unavailable, never an AWS fallback.
3. Establish an authorized, read-only session first. Confirm a fresh board
   identity/firmware and gate status via documented read-only operations.
   No pairing, Wi-Fi changes, PIN changes, or movement. Do not create a cover
   entity or infer a closed gate from a cached label, silence, or an ACK.
4. Use synthetic fixtures for malformed/truncated responses, timeouts,
   disconnects, wrong authentication, multiple devices, and stale/replayed status.
   Ensure logs and diagnostics omit raw identifiers, credentials, and payloads.
5. Validate with consenting owners on physical hardware and compare with
   independent observation. Only consider movement capability after separate
   authentication, command and feedback validation and explicit safety review.

No P2P connection, proprietary binaries or credentials, runtime adapter, or
movement commands are included in beta.2. Do not advertise OURANOS support until
a properly authorized, secure live read-only implementation is verified.
