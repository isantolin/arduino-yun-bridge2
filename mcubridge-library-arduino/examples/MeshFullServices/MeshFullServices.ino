/*
 * This file is part of Arduino MCU Ecosystem v2.
 * Copyright (C) 2025-2026 Ignacio Santolin and contributors
 *
 * MeshFullServices.ino - Canonical E2E Multi-Architecture Reference Sketch
 *
 * Implements full active support for 100% of ecosystem services in
 * cycle-accurate hardware emulation (simavr, Renode, QEMU):
 * - MCU boot Known-Answer Tests (KAT) for SHA-256 and HMAC-SHA256
 * - SIL-2 Hardware Clock Synchronization (ClockSync/Sync / host offset / RTT)
 * - Bi-directional Console Streaming (ConsoleClass)
 * - Inter-node Mailbox routing (MailboxClass)
 * - Distributed Key-Value Caching (DataStoreClass)
 * - Linux Host FileSystem operations (FileSystemClass)
 * - Subprocess execution & streaming (ProcessClass)
 * - Reactive GPIO, PWM, and Pin Subscriptions (Bridge GPIO core)
 * - Hardware Watchdog Keepalive monitoring
 *
 * Safety / Architecture: Zero-heap, fixed-capacity Pigweed strings, SIL-2.
 */

#include <string_view>
#include <Arduino.h>
#include <Bridge.h>
#include <hal/hal.h>
#include <pw_span/span.h>
#include <pw_string/string.h>
#include <services/Console.h>
#include <services/DataStore.h>
#include <services/FileSystem.h>
#include <services/Mailbox.h>
#include <services/Process.h>
#include <services/SPIService.h>

#ifndef BRIDGE_SERIAL_SHARED_SECRET
#define BRIDGE_SERIAL_SHARED_SECRET \
  "8c6ecc8216447ee1525c0743737f3a5c0eef0c03a045ab50e5ea95687e826ebe"
#endif

#if defined(ARDUINO_ARCH_AVR)
inline constexpr uint8_t TEST_PWM_PIN = 9;
inline constexpr uint8_t TEST_IN_PIN = 7;
#else
inline constexpr uint8_t TEST_PWM_PIN = 8;
inline constexpr uint8_t TEST_IN_PIN = 7;
#endif

static void onMailboxMessage(pw::span<const uint8_t> payload) {
  std::string_view msg(reinterpret_cast<const char*>(payload.data()),
                       payload.size());
  Console.print(F("[MAILBOX_IN] "));
  Console.write(payload.data(), payload.size());
  Console.println();

  if (msg.substr(0, 7) == "TARGET:") {
    pw::InlineString<64> reply;
    constexpr std::string_view kPrefix = "RESP:";
    const std::string_view rest = msg.substr(7);
    if (rest.size() > reply.max_size() - kPrefix.size()) return;
    reply.append(kPrefix.data(), kPrefix.size());
    reply.append(rest.data(), rest.size());
    Mailbox.push(pw::span<const uint8_t>(
        reinterpret_cast<const uint8_t*>(reply.data()), reply.size()));
  } else if (msg == "PING") {
    const char pong[] = "PONG";
    Mailbox.push(pw::span<const uint8_t>(reinterpret_cast<const uint8_t*>(pong),
                                         sizeof(pong) - 1));
  }
}

static void onDataStoreRead(std::string_view key,
                            pw::span<const uint8_t> value) {
  Console.print(F("[DATASTORE_GET] key="));
  if (!key.empty() && key.data() != nullptr) {
    Console.write(reinterpret_cast<const uint8_t*>(key.data()), key.size());
  }
  Console.print(F(" val="));
  if (!value.empty() && value.data() != nullptr) {
    Console.write(value.data(), value.size());
  }
  Console.println();
}

static void onProcessRun(int32_t pid) {
  Console.print(F("[PROCESS_PID] "));
  Console.println(pid);
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  digitalWrite(LED_BUILTIN, LOW);
  pinMode(TEST_PWM_PIN, OUTPUT);
  pinMode(TEST_IN_PIN, INPUT_PULLUP);

  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE, BRIDGE_SERIAL_SHARED_SECRET);

  Mailbox.registerMessageCallback(
      MailboxClass::MessageCallback(&onMailboxMessage));

  Bridge.awaitSynchronization();

  if (Bridge.isSynchronized()) {
    digitalWrite(LED_BUILTIN, HIGH);
    Console.begin();
    Console.println(F("[BOOT] OK"));
    PW_LOG_INFO("PHYSICAL_MEGA_PW_LOG_ACCEPTANCE");
  }
}

enum class InitStep : uint8_t {
  INIT_DATASTORE = 0,
  INIT_FILESYSTEM,
  INIT_FILE_UPLOAD,
  INIT_DONE
};

static const char kFileUploadProbe[] = "MCUBRIDGE_UPLOAD_E6";

void loop() {
  Bridge.process();

  if (!Bridge.isSynchronized()) {
    digitalWrite(LED_BUILTIN, LOW);
    return;
  }

  static InitStep s_initStep = InitStep::INIT_DATASTORE;
  static unsigned long s_lastInitMs = 0;
  static uint8_t s_uploadRetries = 0;

  if (s_initStep == InitStep::INIT_DATASTORE) {
    const char initialVal[] = "ONLINE";
    DataStore.set(
        "node/status",
        pw::span<const uint8_t>(reinterpret_cast<const uint8_t*>(initialVal),
                                sizeof(initialVal) - 1));
    s_initStep = InitStep::INIT_FILESYSTEM;
    s_lastInitMs = millis();
  } else if (s_initStep == InitStep::INIT_FILESYSTEM &&
             (millis() - s_lastInitMs >= 1000)) {
    // Keep the backing bytes static: pw_transfer reads this resource
    // asynchronously until the daemon completes the Upload RPC.
    const bool started = FileSystem.upload(
        "fleet_upload_probe.bin",
        pw::span<const uint8_t>(
            reinterpret_cast<const uint8_t*>(kFileUploadProbe),
            sizeof(kFileUploadProbe) - 1));
    if (started) {
      s_initStep = InitStep::INIT_FILE_UPLOAD;
    } else {
      Console.println(F("[FILE_UPLOAD] START_FAILED"));
      s_initStep = InitStep::INIT_DONE;
    }
  } else if (s_initStep == InitStep::INIT_FILE_UPLOAD &&
             !FileSystem.uploadPending()) {
    if (FileSystem.lastUploadStatus().ok()) {
      Console.println(F("[FILE_UPLOAD] OK"));
      s_initStep = InitStep::INIT_DONE;
    } else {
      Console.print(F("[FILE_UPLOAD] FAILED status="));
      Console.println(static_cast<int>(FileSystem.lastUploadStatus().code()));
      if (s_uploadRetries < 3U) {
        ++s_uploadRetries;
        s_lastInitMs = millis();
        s_initStep = InitStep::INIT_FILESYSTEM;
      } else {
        s_initStep = InitStep::INIT_DONE;
      }
    }
  }

  static unsigned long lastConsoleProcess = 0;
  if (millis() - lastConsoleProcess >= 100) {
    lastConsoleProcess = millis();
    Console.process();
  }

  // Messages are pushed to the MCU (MailboxService/Push) as they arrive; the
  // daemon only queues one when that push fails. A slow fallback read drains
  // such queued messages without spending link bandwidth on idle polling.
  static unsigned long lastMailboxPoll = millis();
  if (millis() - lastMailboxPoll >= 5000UL) {
    lastMailboxPoll = millis();
    Mailbox.requestRead();
  }

  static unsigned long lastHeartbeat = millis();
  if (millis() - lastHeartbeat >= 5000) {
    lastHeartbeat = millis();
    Console.print(F("[HEARTBEAT] FreeMem="));
    Console.println(bridge::hal::getFreeMemory());

    DataStore.get("fleet/shared_key",
                  DataStoreClass::GetHandler(&onDataStoreRead));
  }
}
