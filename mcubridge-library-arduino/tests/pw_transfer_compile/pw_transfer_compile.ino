#include <Arduino.h>
#include <Bridge.h>
#include <array>
#include <pw_stream/memory_stream.h>
#include <pw_transfer/handler.h>
#include <services/FileSystem.h>

#if !defined(ARDUINO_ARCH_AVR) && !defined(__AVR__)
#error "This integration sketch requires an AVR microcontroller."
#endif

namespace {

constexpr uint32_t kLocalResourceId = 0x1001;
// Gateway resource 1 is its bounded in-memory transfer resource.
constexpr uint32_t kRemoteResourceId = 1U;

std::array<pw::ByteSpan::element_type, 32> resource_bytes{};
pw::stream::MemoryReader resource_reader{
    pw::ConstByteSpan(resource_bytes.data(), resource_bytes.size())};
pw::transfer::ReadOnlyHandler resource_handler{kLocalResourceId,
                                               resource_reader};

std::array<pw::ByteSpan::element_type, 64> client_output_bytes{};
pw::stream::MemoryWriter client_output{
    pw::ByteSpan(client_output_bytes.data(), client_output_bytes.size())};

void OnClientReadComplete(pw::Status status) { (void)status; }

// Retain the public Client::Read call as a firmware compile gate. This
// compile-only sketch has no live Gateway peer; the host integration suite
// separately starts and cancels a real read on Bridge's shared cooperative
// Thread<1, 1>.
void StartRemoteRead() {
  auto result = Bridge.transferClient().Read(kRemoteResourceId, client_output,
                                             OnClientReadComplete);
  (void)result;
}

#if BRIDGE_ENABLE_FILESYSTEM
// ADR-0007 (E6): MCU -> Linux upload API. The buffer must outlive the
// upload, so it is static.
std::array<uint8_t, 16> upload_bytes{};

void StartUpload() {
  if (FileSystemClass::uploadPending()) return;
  const bool started = FileSystemClass::upload(
      "logs/boot.bin",
      pw::span<const uint8_t>(upload_bytes.data(), upload_bytes.size()));
  (void)started;
  (void)FileSystemClass::lastUploadStatus();
}
#endif

}  // namespace

void setup() {
  Bridge.begin(rpc::RPC_DEFAULT_BAUDRATE);
  if (!Bridge.transferService().RegisterHandler(resource_handler)) {
    Bridge.enterSafeState();
  }
  if (millis() == 0xFFFFFFFFUL) {
    StartRemoteRead();
#if BRIDGE_ENABLE_FILESYSTEM
    StartUpload();
#endif
  }
}

void loop() { Bridge.process(); }
