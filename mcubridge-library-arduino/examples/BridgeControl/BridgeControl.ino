/*
 * BridgeControl - Sketch Funcional con Password en Runtime
 *
 * [CONFIGURACIÓN]
 * Para ahorrar memoria (Flash/RAM) desactivando servicios (Process, FileSystem,
 * etc.), DEBES editar el archivo de la librería:
 * -> mcubridge-library-arduino/src/config/bridge_config.h
 *
 * Cambiar los #define BRIDGE_ENABLE_... de 1 a 0 según sea necesario.
 */

#include <Bridge.h>
#include <pw_span/span.h>
#include <services/Console.h>
#include <services/FileSystem.h>
#include <services/Mailbox.h>
#include <services/Process.h>

// [MIL-SPEC] Shared secret must match the daemon configuration.
#ifndef BRIDGE_SERIAL_SHARED_SECRET
#define BRIDGE_SERIAL_SHARED_SECRET \
  "8c6ecc8216447ee1525c0743737f3a5c0eef0c03a045ab50e5ea95687e826ebe"
#endif

void setup() {
#if defined(BRIDGE_QEMU_UART0)
  // QEMU drains this pre-daemon marker before attaching the serial daemon.
  // It distinguishes a guest that never reaches Arduino setup() from a
  // Bridge startup/POST failure without injecting diagnostics into the
  // authenticated protocol stream.
  Serial0.begin(rpc::RPC_DEFAULT_BAUDRATE);
  Serial0.println("BRIDGE_QEMU_SETUP_ENTERED");
#endif
  pinMode(LED_BUILTIN, OUTPUT);
  digitalWrite(LED_BUILTIN, LOW);

  // [SIL-2] PROHIBIDO usar Serial.print() si comparte puerto con el Bridge.
  // En emulación, Serial (UART0) es el canal del protocolo. Cualquier texto
  // enviado aquí corromperá el stream HDLC y bloqueará la sincronización.

  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, BRIDGE_SERIAL_SHARED_SECRET);
#if defined(BRIDGE_QEMU_UART0)
  if (!Bridge.isPostPassed()) {
    Serial0.println("BRIDGE_QEMU_POST_OR_BEGIN_FAILED");
  }
#endif

  Bridge.onStatus(BridgeClass::StatusHandler(
      [](pw::Status status, pw::span<const uint8_t> payload) {
        (void)payload;
        // Solo imprimir errores graves para evitar saturación
        if (!status.ok()) {
          Console.print(F("Error de Estado: 0x"));
          Console.println(static_cast<uint8_t>(status.code()), HEX);
        }
      }));

  // [SIL-2] Bounded synchronization: abort to safe state if Linux unreachable.
  Bridge.awaitSynchronization();

  // Una vez sincronizado, Console es seguro porque viaja dentro de marcos RPC.
  if (Bridge.isSynchronized()) {
    Console.begin();
    Console.println(F("Bridge sincronizado y operando."));
  }
}

void loop() {
  Bridge.process();

  static unsigned long lastMailboxCheck = 0;
  // Fallback only: messages are pushed to the MCU as they arrive and are
  // queued for MailboxService/Read only when that push fails.
  if (millis() - lastMailboxCheck > 5000UL) {
    lastMailboxCheck = millis();
#if BRIDGE_ENABLE_MAILBOX
    if (Bridge.isSynchronized()) {
      Mailbox.requestRead();
    }
#endif
  }
}
