# McuBridge Credential Rotation

Secure deployments require the MCU, the Linux daemon, and the Cloud Gateway to agree on the same shared materials. This guide explains how to regenerate those secrets with the provided tooling and how to keep the Arduino firmware synchronized without leaking credentials into version control.

## Rotation Flow Overview

```mermaid
flowchart TD
    subgraph Workstation
        A[hardware_harness.py rotate] -->|SSH| B
    end

    subgraph MCU Device
        B[mcubridge-rotate-credentials] --> C[Generate 32-byte secret]
        C --> D[Write to UCI config]
        D --> E[Restart daemon]
        E --> F[Return SERIAL_SECRET=...]
    end

    subgraph Arduino IDE
        F -->|Copy snippet| G[#define BRIDGE_SERIAL_SHARED_SECRET]
        G --> H[Compile & Upload sketch]
    end

    H --> I{Handshake OK?}
    I -->|Yes| J[✓ Link synchronized]
    I -->|No| K[Check troubleshooting]
```

## When to rotate

- **Before shipping a device**: The repository ships with placeholder secrets so the bridge works immediately after flashing. Rotate them before exposing the hardware outside of a lab network.
- **After servicing hardware**: Any time the MCU or daemon image is reflashed on an untrusted bench.
- **On a schedule**: Align with your org’s security cadence (e.g., every 90 days) so Cloud credentials and serial secrets do not become stale.

## Quick rotation from your workstation

```sh
# Rotate credentials on a remote MCU and print the sketch snippet.
python3 tools/emulation/hardware_harness.py rotate --host <mcu-ip>
```

What happens:

1. The script connects via SSH (default user `root`) and runs `/usr/bin/mcubridge-rotate-credentials` on the device.
2. The helper writes the regenerated serial shared secret to UCI (`/etc/config/mcubridge`) and restarts the daemon.
3. The script captures the freshly generated serial shared secret (stored in `mcubridge.general.serial_shared_secret`, also printed as `SERIAL_SECRET=...`) and prints a ready-to-paste snippet:

   ```c
   #define BRIDGE_SERIAL_SHARED_SECRET "<hex-secret>"
   ```

   Drop that line near the top of every sketch (before `#include <Bridge.h>`).
4. Optional: pass `--emit-sketch-snippet path/to/secret.h` if you prefer the helper to write the snippet to a header that you `#include` from your sketch sources.

### Rotating without SSH

You can run the same helper locally to update bootstrap images or CI artifacts by pointing `--local` to the UCI config directory inside your rootfs (for example, `build_dir/root-ath79/etc/config`):

```sh
sudo python3 tools/emulation/hardware_harness.py rotate --local build/rootfs/etc/config \
  --emit-sketch-snippet my_project/BridgeSecret.inc
```

The CLI sets `UCI_CONFIG_DIR` to the provided path, invokes `mcubridge/scripts/mcubridge_rotate_credentials.py`, and (optionally) drops a snippet file that you can include from multiple sketches.

## LuCI workflow

The **Services → McuBridge → Credentials & TLS** page now shows an "Arduino Secret Template" block once the rotation succeeds. Use the **Copy snippet** button to paste the synchronized `BRIDGE_SERIAL_SHARED_SECRET` line directly into your sketch (before `#include <Bridge.h>`) or into a local header that you manage inside your project.

## Interactive Pigweed Console

`pw bridge-console` uses the same LinkSync v2 HMAC calculations and `LinkCipher` as the daemon. On OpenWrt it reads the shared secret from UCI; on a workstation set `MCUBRIDGE_SERIAL_SHARED_SECRET` in the process environment. It refuses to start without a secret unless `--insecure` is explicitly supplied for an isolated development link. The console encrypts and decrypts HDLC frames before passing them to upstream `pw_hdlc.rpc.HdlcRpcClient`; LinkReset/LinkSync must be re-established by restarting the console.

## Verifying the new material

1. Rebuild or re-upload your Arduino sketch so it includes the updated `#define BRIDGE_SERIAL_SHARED_SECRET "..."` line (or the header where you stored that snippet).
2. Run `python3 tools/emulation/hardware_harness.py run --host <mcu>` or use the LuCI "Run smoke test" button to confirm Linux ↔ MCU communication still succeeds.
3. Check daemon logs via `logread | grep mcubridge` or the LuCI status panel for `handshake` entries. Any `serial handshake rejected` messages typically mean the MCU firmware did not pick up the new header yet.

## Operational checklist

- Track which devices have been rotated by tagging them in your asset inventory or by storing the `SERIAL_SECRET=...` line that `python3 tools/emulation/hardware_harness.py rotate` prints during automation runs.
- If you mirror secrets into another system (e.g., provisioning service), parse the `SERIAL_SECRET=...` line printed by `/usr/bin/mcubridge-rotate-credentials` (invoked by the LuCI Credentials view via `fs.exec` or remotely via `hardware_harness.py rotate`).
- Keep any snippet/header file with `BRIDGE_SERIAL_SHARED_SECRET` out of version control (or encrypt it) so each device preserves its unique material.
- Store TLS assets separately from the credential file. If you use mutual TLS (mTLS), manage client certificates explicitly and keep them out of version control.

Following this workflow keeps the MCU and daemon secrets aligned and makes rotations a repeatable, scriptable process that you can embed in CI, provisioning scripts, or LuCI itself.

## Troubleshooting

### Common HMAC / Handshake Errors

| Symptom | Likely Cause | Resolution |
|---------|--------------|------------|
| `serial handshake rejected` | MCU secret differs from daemon | Re-upload sketch with correct `BRIDGE_SERIAL_SHARED_SECRET` |
| `HMAC verification failed` | Secret mismatch or corrupted frame | Verify hex string has no typos; check serial baud rate (115200) |
| `Handshake timeout` | MCU not responding | Confirm MCU is powered and serial link connected |
| `LinkSync` authentication mismatch | Different secrets, a v1/v2 mismatch, or erased MCU boot-epoch storage | Confirm the shared secret; rotate it after AVR EEPROM erase |
| `Key derivation error` | Invalid secret length | Ensure secret is exactly 64 hex chars (32 bytes) |

### Manual Verification with local status

After rotation, verify end-to-end connectivity by checking `/tmp/mcubridge_status.json`:

```sh
# Read the status snapshot (tmpfs)
cat /tmp/mcubridge_status.json
```

Expected JSON output containing status (e.g. via `ubus call mcubridge status` or `/tmp/mcubridge_status.json`):
```json
{"bridge":{"is_synchronized":true,"mcu_version":{"major":2,"minor":8,"patch":9}},...}
```

If `is_synchronized` is `false`, the handshake failed—check the errors above.

### Log Analysis

```sh
# Real-time daemon logs (filter handshake events)
logread -f | grep -E 'mcubridge.*(handshake|HMAC|nonce)'

# Last 50 handshake-related entries
logread | grep mcubridge | grep -i handshake | tail -50
```

Key log fields to inspect:
- `handshake_state`: Progresses through the daemon FSM (`unsynchronized`, `resetting`, `syncing`, `confirming`, `synchronized`).
- `LINK_SYNC_RESP auth mismatch` or nonce-mismatch messages indicate failed response verification.
- Handshake v2 verifies the MCU proof over both nonces and derives fresh session keys. Protected-frame counters reject repeated or older frames. The MCU boot epoch must remain intact: rotate the secret after an AVR EEPROM chip erase. The plaintext `LinkReset` control remains a denial-of-service risk because transport access can force a new handshake.
