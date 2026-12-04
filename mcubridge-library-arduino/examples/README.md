# Arduino MCU Bridge Examples

The sketches under `mcubridge-library-arduino/examples/` act as smoke tests for the MCU library after the November 2025 refresh.

## BridgeControl

- Exercises the main McuBridge flow over UART/TTY: mailbox handling, GPIO callbacks, and `STATUS_*` frames from Linux.
- Uses `Bridge.onDigitalReadResponse`, `Bridge.onMailboxMessage`, and `Bridge.onStatus` to react to asynchronous events without busy loops.
- Handy to confirm that the Python daemon and the MCU share the same serial secret before layering more services.

## BridgeWiFi

- Implements a wireless TCP bridge over WiFi (ESP32, WiFiNINA, WiFi101).
- Connects to an access point, establishes a TCP stream to the OpenWrt daemon (e.g. `wifi://192.168.1.1:9000`), and forwards frames with automatic reconnection.
- Demonstrates how to pass a `WiFiClient` directly to `Bridge.begin(client)`.

## BridgeBluetooth

- Implements a wireless Bluetooth SPP (Serial Port Profile) or BLE UART bridge.
- Provides a wireless bridge interface for cable-free deployment (e.g. ESP32 `BluetoothSerial`).
- Uses the Nano ESP32's `Serial1` for an external transparent Bluetooth UART module; its ESP32-S3 does not provide Classic SPP through `BluetoothSerial`.
- Connects transparently to the daemon running on `/dev/rfcomm0` or a virtual serial port.

## BridgeCloud

- Reference implementation for connecting to the centralized `mcubridge-gateway` cloud hub.
- Demonstrates real-time sensor/pin telemetry streaming via `Bridge.sendPinEvent()` over the `pw_rpc` `GpioService/SubscribePins` server stream (`HDLC_ADDRESS_RPC = 1`).
- Handles remote actuator and control RPCs issued by northbound cloud clients and correlated via `call_id` / `sequence_id`.
- If the local telemetry send fails, the example turns off `LED_BUILTIN` and, when Console support is enabled, emits a diagnostic through the Bridge Console (`HDLC_ADDRESS_CONSOLE = 3`). A successful local send is not a cloud-delivery acknowledgement.

## Quick build and upload

Compile and upload any example via `arduino-cli`:

```sh
# Replace <SketchDir> with BridgeControl
arduino-cli compile --fqbn arduino:avr:mcu mcubridge-library-arduino/examples/<SketchDir>
arduino-cli upload --fqbn arduino:avr:mcu --port /dev/ttyACM0 \
  mcubridge-library-arduino/examples/<SketchDir>
```

The active CI compilation matrix builds every example for Arduino Mega 2560 and Nano ESP32. Cycle-accurate simavr runs on the Mega and QEMU emulates the ESP32-S3. SAMD21 is retained only as an ARM Cortex-M0+ Bazel toolchain platform; Bridge firmware support is paused until Pigweed upstream supplies the required hardware APIs.
The matrix installs the AVR and Arduino ESP32 cores plus WiFiNINA, and sets the C++17 flags required by the library. Manual builds must use equivalent core configuration.

Tips:

1. Set `BRIDGE_SERIAL_SHARED_SECRET` in the sketch using the snippet from LuCI's *Credentials & TLS* tab (or `python3 tools/hardware_harness.py rotate`) before flashing.
2. PlatformIO users can point `src_dir` to the example inside an `arduino_yun` environment to reuse the same macros.
3. The Bridge UART carries `pw_hdlc`-framed binary traffic (`0x7E`-delimited); do not attach a text serial monitor to that port while the Bridge is running. Use the Bridge Console/Gateway for text diagnostics, or `tools/console/pw_bridge_console.py` for interactive `pw_rpc`/`pw_hdlc` diagnostics from Linux.

## Suggested validation flow

1. Flash `BridgeControl.ino` and restart the daemon (`/etc/init.d/mcubridge restart`).
2. From Linux run `mcubridge-client-examples/mailbox_read_test.py` to send `ON`/`OFF` messages and verify the LED reacts.
3. When you need interactive protocol diagnostics, use `tools/console/pw_bridge_console.py` from Linux to inspect `pw_hdlc` / `pw_rpc` traffic and tokenized logs without relying on sketch-only debug APIs.

These steps keep the examples aligned with the modern stack (TLS enabled by default, strong handshake, and Cloud topics) described in [PROTOCOL.md](../../../docs/PROTOCOL.md).
