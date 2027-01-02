#include <array>
#include <chrono>
#include <cstddef>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>
#include <vector>

#include "gateway_core.h"
#include "pw_string/string_builder.h"
#include "pw_unit_test/framework.h"

namespace {
namespace gateway = mcubridge::gateway::core;

class TemporaryDirectory {
 public:
  TemporaryDirectory() {
    char pattern[] = "/tmp/mcubridge-gateway-test-XXXXXX";
    char* created = ::mkdtemp(pattern);
    if (created != nullptr) path_ = created;
  }
  TemporaryDirectory(const TemporaryDirectory&) = delete;
  TemporaryDirectory& operator=(const TemporaryDirectory&) = delete;
  ~TemporaryDirectory() {
    if (!path_.empty()) {
      std::error_code error;
      std::filesystem::remove_all(path_, error);
    }
  }
  const std::filesystem::path& path() const { return path_; }

 private:
  std::filesystem::path path_;
};

bool WriteTextFile(const std::filesystem::path& path,
                   const std::string& contents) {
  std::ofstream output(path);
  output << contents;
  return output.good();
}

TEST(GatewayPrincipalIdTest, AcceptsValidIdentifiers) {
  EXPECT_TRUE(gateway::IsValidPrincipalId("device-01"));
  EXPECT_TRUE(gateway::IsValidPrincipalId("operator_01"));
  EXPECT_TRUE(gateway::IsValidPrincipalId("A9"));
  EXPECT_TRUE(gateway::IsValidPrincipalId(std::string(128, 'a')));
}

TEST(GatewayPrincipalIdTest, RejectsInvalidIdentifiers) {
  EXPECT_FALSE(gateway::IsValidPrincipalId(""));
  EXPECT_FALSE(gateway::IsValidPrincipalId("-device"));
  EXPECT_FALSE(gateway::IsValidPrincipalId("_device"));
  EXPECT_FALSE(gateway::IsValidPrincipalId("device.name"));
  EXPECT_FALSE(gateway::IsValidPrincipalId("device/name"));
  EXPECT_FALSE(gateway::IsValidPrincipalId("device name"));
  EXPECT_FALSE(gateway::IsValidPrincipalId(std::string(129, 'a')));
}

TEST(GatewayAclTest, EmptyPathDeniesAllDispatches) {
  pw::StringBuffer<256> error;
  auto acl = gateway::GatewayAcl::Load("", error);
  ASSERT_TRUE(acl.ok());
  EXPECT_EQ(acl->size(), 0U);
  EXPECT_FALSE(acl->Allows("operator-01", "device-01",
                           "rpc.pb.SystemService/GetVersion"));
}

TEST(GatewayAclTest, LoadsCommentsAndMatchesExactRules) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto path = temp.path() / "gateway.acl";
  ASSERT_TRUE(WriteTextFile(
      path,
      "# client device operation\n"
      "\n"
      "operator-01 device-01 rpc.pb.SystemService/GetVersion # comment\n"
      "operator-02 device-02 rpc.pb.GpioService/DigitalWrite\n"));
  pw::StringBuffer<256> error;
  auto acl = gateway::GatewayAcl::Load(path.string(), error);
  ASSERT_TRUE(acl.ok());
  EXPECT_EQ(acl->size(), 2U);
  EXPECT_TRUE(acl->Allows("operator-01", "device-01",
                          "rpc.pb.SystemService/GetVersion"));
  EXPECT_FALSE(acl->Allows("operator-01", "device-02",
                           "rpc.pb.SystemService/GetVersion"));
  EXPECT_FALSE(acl->Allows("operator-01", "device-01",
                           "rpc.pb.GpioService/DigitalWrite"));
}


TEST(GatewayAclTest, TelemetryQueryRequiresExplicitDeviceRule) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto path = temp.path() / "gateway.acl";
  pw::StringBuffer<256> error;
  ASSERT_TRUE(WriteTextFile(
      path,
      "operator-01 device-01 mcubridge.gateway.GatewayControl/GetTelemetry\n"));
  auto acl = gateway::GatewayAcl::Load(path.string(), error);
  ASSERT_TRUE(acl.ok());
  EXPECT_TRUE(acl->Allows(
      "operator-01", "device-01",
      "mcubridge.gateway.GatewayControl/GetTelemetry"));
  EXPECT_FALSE(acl->Allows(
      "operator-01", "device-02",
      "mcubridge.gateway.GatewayControl/GetTelemetry"));
  EXPECT_FALSE(acl->Allows(
      "operator-01", "device-01",
      "mcubridge.gateway.GatewayControl/Dispatch"));
}

TEST(GatewayAclTest, WildcardsMatchWholeFieldsOnly) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto path = temp.path() / "gateway.acl";
  ASSERT_TRUE(WriteTextFile(
      path,
      "operator-01 * rpc.pb.SystemService/GetVersion\n"
      "operator-02 device-02 *\n"
      "operator-03 device-* *\n"));
  pw::StringBuffer<256> error;
  auto acl = gateway::GatewayAcl::Load(path.string(), error);
  ASSERT_TRUE(acl.ok());
  EXPECT_TRUE(acl->Allows("operator-01", "device-99",
                          "rpc.pb.SystemService/GetVersion"));
  EXPECT_FALSE(acl->Allows("operator-01", "device-99",
                           "rpc.pb.SystemService/Ping"));
  EXPECT_TRUE(acl->Allows("operator-02", "device-02",
                          "rpc.pb.SystemService/Ping"));
  EXPECT_FALSE(acl->Allows("operator-02", "device-03",
                           "rpc.pb.SystemService/Ping"));
  EXPECT_FALSE(acl->Allows("operator-03", "device-01",
                           "rpc.pb.SystemService/Ping"));
}

TEST(GatewayAclTest, RejectsMalformedRulesAndWildcardClient) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto path = temp.path() / "gateway.acl";
  pw::StringBuffer<256> error;
  ASSERT_TRUE(WriteTextFile(path, "operator-01 device-01\n"));
  EXPECT_FALSE(gateway::GatewayAcl::Load(path.string(), error).ok());
  ASSERT_TRUE(WriteTextFile(
      path, "* device-01 rpc.pb.SystemService/GetVersion\n"));
  EXPECT_FALSE(gateway::GatewayAcl::Load(path.string(), error).ok());
  ASSERT_TRUE(WriteTextFile(
      path, "operator-01 device-01 rpc.pb.SystemService/GetVersion extra\n"));
  EXPECT_FALSE(gateway::GatewayAcl::Load(path.string(), error).ok());
}

TEST(GatewayAclTest, MissingFileReturnsFailure) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  pw::StringBuffer<256> error;
  auto acl = gateway::GatewayAcl::Load(
      (temp.path() / "missing.acl").string(), error);
  EXPECT_FALSE(acl.ok());
}


TEST(TransferHandlerRegistrationTest, RollsBackAfterFirstRequiredFailure) {
  std::vector<size_t> attempted;
  std::vector<size_t> registered;
  bool rolled_back = false;

  const bool success = gateway::RegisterRequiredTransferHandlers(
      3U,
      [&](size_t index) {
        attempted.push_back(index);
        if (index == 1U) return false;
        registered.push_back(index);
        return true;
      },
      [&] {
        rolled_back = true;
        registered.clear();
      });

  EXPECT_FALSE(success);
  EXPECT_TRUE(rolled_back);
  ASSERT_EQ(attempted.size(), 2U);
  EXPECT_EQ(attempted[0], 0U);
  EXPECT_EQ(attempted[1], 1U);
  EXPECT_TRUE(registered.empty());
}


TEST(TelemetrySnapshotStoreTest, StoresAndRetrievesBoundedSnapshot) {
  gateway::TelemetrySnapshotStore store;
  const auto now = gateway::TelemetrySnapshotStore::Clock::now();
  gateway::TelemetrySnapshot snapshot;
  snapshot.daemon_metrics = {std::byte{1}, std::byte{2}};
  snapshot.captured_at_unix_ms = 1234U;
  ASSERT_TRUE(store.Update("device-01", snapshot, now).ok());
  auto result = store.Get("device-01", now);
  ASSERT_TRUE(result.ok());
  ASSERT_EQ(result->daemon_metrics.size(), 2U);
  EXPECT_EQ(std::to_integer<unsigned>(result->daemon_metrics[0]), 1U);
  EXPECT_EQ(result->captured_at_unix_ms, 1234U);
}

TEST(TelemetrySnapshotStoreTest, AcceptsMaximumAggregatePayload) {
  gateway::TelemetrySnapshotStore store;
  gateway::TelemetrySnapshot snapshot;
  snapshot.daemon_metrics.assign(gateway::kMaxTelemetryBlobBytes,
                                 std::byte{0x6d});
  snapshot.system_status.assign(gateway::kMaxTelemetryBlobBytes,
                                std::byte{0x73});
  snapshot.bridge_snapshot.assign(gateway::kMaxTelemetryBlobBytes,
                                  std::byte{0x62});
  snapshot.handshake_snapshot.assign(gateway::kMaxTelemetryBlobBytes,
                                     std::byte{0x68});
  const auto now = gateway::TelemetrySnapshotStore::Clock::now();

  EXPECT_TRUE(store.Update("device-max", snapshot, now).ok());
  auto retrieved = store.Get("device-max", now);
  ASSERT_TRUE(retrieved.ok());
  const size_t aggregate_bytes =
      retrieved->daemon_metrics.size() + retrieved->system_status.size() +
      retrieved->bridge_snapshot.size() + retrieved->handshake_snapshot.size();
  EXPECT_EQ(aggregate_bytes, 4U * gateway::kMaxTelemetryBlobBytes);
}

TEST(TelemetrySnapshotStoreTest, MergesIncrementalUpdatesWithoutWipingBlobs) {
  gateway::TelemetrySnapshotStore store;
  const auto t0 = gateway::TelemetrySnapshotStore::Clock::now();

  gateway::TelemetrySnapshot first;
  first.daemon_metrics = {std::byte{0x11}, std::byte{0x22}};
  first.system_status = {std::byte{0x33}};
  first.captured_at_unix_ms = 1000U;
  ASSERT_TRUE(store.Update("device-01", first, t0).ok());

  gateway::TelemetrySnapshot second;
  second.bridge_snapshot = {std::byte{0x44}};
  second.captured_at_unix_ms = 2000U;
  ASSERT_TRUE(
      store.Update("device-01", second, t0 + std::chrono::seconds(1)).ok());

  gateway::TelemetrySnapshot third;
  third.handshake_snapshot = {std::byte{0x55}};
  third.event_topic = "br/evt/rpc.pb.GpioService/SubscribePins";
  third.event_blob = {std::byte{0x66}, std::byte{0x77}};
  third.captured_at_unix_ms = 3000U;
  ASSERT_TRUE(
      store.Update("device-01", third, t0 + std::chrono::seconds(2)).ok());

  auto merged = store.Get("device-01", t0 + std::chrono::seconds(2));
  ASSERT_TRUE(merged.ok());
  EXPECT_EQ(merged->daemon_metrics, first.daemon_metrics);
  EXPECT_EQ(merged->system_status, first.system_status);
  EXPECT_EQ(merged->bridge_snapshot, second.bridge_snapshot);
  EXPECT_EQ(merged->handshake_snapshot, third.handshake_snapshot);
  EXPECT_EQ(merged->event_topic, third.event_topic);
  EXPECT_EQ(merged->event_blob, third.event_blob);
  EXPECT_EQ(merged->captured_at_unix_ms, 3000U);

  // Empty-payload discrete events still update the event pair cleanly.
  gateway::TelemetrySnapshot fourth;
  fourth.event_topic = "br/evt/mcubridge/ping";
  fourth.captured_at_unix_ms = 4000U;
  ASSERT_TRUE(
      store.Update("device-01", fourth, t0 + std::chrono::seconds(3)).ok());

  auto after_empty_event = store.Get("device-01", t0 + std::chrono::seconds(3));
  ASSERT_TRUE(after_empty_event.ok());
  EXPECT_EQ(after_empty_event->daemon_metrics, first.daemon_metrics);
  EXPECT_EQ(after_empty_event->system_status, first.system_status);
  EXPECT_EQ(after_empty_event->event_topic, "br/evt/mcubridge/ping");
  EXPECT_TRUE(after_empty_event->event_blob.empty());
  EXPECT_EQ(after_empty_event->captured_at_unix_ms, 4000U);
}

TEST(TelemetrySnapshotStoreTest, RejectsOversizedPayload) {
  gateway::TelemetrySnapshotStore store;
  gateway::TelemetrySnapshot snapshot;
  snapshot.daemon_metrics.resize(gateway::kMaxTelemetryBlobBytes + 1U);
  EXPECT_FALSE(store.Update("device-01", std::move(snapshot)).ok());

  gateway::TelemetrySnapshot bad_topic;
  bad_topic.event_topic.assign(gateway::kMaxTelemetryTopicBytes + 1U, 't');
  EXPECT_FALSE(store.Update("device-01", std::move(bad_topic)).ok());

  gateway::TelemetrySnapshot bad_event;
  bad_event.event_blob.resize(gateway::kMaxTelemetryBlobBytes + 1U);
  EXPECT_FALSE(store.Update("device-01", std::move(bad_event)).ok());
  EXPECT_EQ(store.size(), 0U);
}

TEST(TelemetrySnapshotStoreTest, ExpiresSnapshotsAtTtlBoundary) {
  gateway::TelemetrySnapshotStore store;
  const auto now = gateway::TelemetrySnapshotStore::Clock::now();
  ASSERT_TRUE(store.Update("device-01", {}, now).ok());

  const auto expires_at = now + gateway::kTelemetrySnapshotTtl;
  EXPECT_EQ(store.size(expires_at), 0U);
  EXPECT_FALSE(store.Get("device-01", expires_at).ok());
}


TEST(TelemetrySnapshotStoreTest, ReadsDoNotExtendSnapshotTtl) {
  gateway::TelemetrySnapshotStore store;
  const auto now = gateway::TelemetrySnapshotStore::Clock::now();
  ASSERT_TRUE(store.Update("device-01", {}, now).ok());
  ASSERT_TRUE(store.Get("device-01",
                        now + std::chrono::minutes(9)).ok());
  EXPECT_FALSE(store.Get("device-01",
                         now + gateway::kTelemetrySnapshotTtl +
                             std::chrono::milliseconds(1)).ok());
}

TEST(TelemetrySnapshotStoreTest, EvictsOldestWhenDeviceLimitIsReached) {
  gateway::TelemetrySnapshotStore store;
  const auto now = gateway::TelemetrySnapshotStore::Clock::now();
  for (size_t i = 0; i < gateway::kMaxTelemetryDevices; ++i) {
    gateway::TelemetrySnapshot snapshot;
    ASSERT_TRUE(store.Update("device-" + std::to_string(i),
                             std::move(snapshot),
                             now + std::chrono::milliseconds(i)).ok());
  }
  ASSERT_EQ(store.size(now + std::chrono::minutes(1)),
            gateway::kMaxTelemetryDevices);
  ASSERT_TRUE(store.Update("device-new", {},
                           now + std::chrono::minutes(2)).ok());
  EXPECT_EQ(store.size(now + std::chrono::minutes(2)),
            gateway::kMaxTelemetryDevices);
  EXPECT_FALSE(store.Get("device-0",
                         now + std::chrono::minutes(2)).ok());
  EXPECT_TRUE(store.Get("device-new",
                        now + std::chrono::minutes(2)).ok());
}

TEST(ClientSessionRegistryTest, RejectsDuplicatesAndProtectsCurrentOwner) {
  gateway::ClientSessionRegistry registry;
  int first_session = 0;
  int second_session = 0;
  EXPECT_TRUE(registry.Register("operator-01", &first_session).ok());
  EXPECT_FALSE(registry.Register("operator-01", &second_session).ok());
  EXPECT_EQ(registry.size(), 1U);
  registry.Unregister("operator-01", &second_session);
  EXPECT_EQ(registry.size(), 1U);
  registry.Unregister("operator-01", &first_session);
  EXPECT_EQ(registry.size(), 0U);
}

TEST(GatewayStagingTest, CreatesPrivateClientAndDeviceDirectories) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto root = temp.path() / "staging";
  pw::StringBuffer<256> error;
  ASSERT_TRUE(gateway::PrepareStagingRoot(root, error).ok());
  for (const auto& path : {root, root / "clients", root / "devices"}) {
    struct stat info {};
    ASSERT_EQ(::stat(path.c_str(), &info), 0);
    EXPECT_EQ(info.st_mode & 0777U, 0700U);
  }
}

TEST(GatewayStagingTest, RejectsSymlinkedStagingRoot) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto target = temp.path() / "target";
  const auto link = temp.path() / "staging-link";
  std::filesystem::create_directories(target);
  std::filesystem::create_directory_symlink(target, link);
  pw::StringBuffer<256> error;
  EXPECT_FALSE(gateway::PrepareStagingRoot(link, error).ok());
}

TEST(GatewayFileStorageTest, ReadsFileWithinConfiguredBound) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto path = temp.path() / "payload.bin";
  ASSERT_TRUE(WriteTextFile(path, "abc"));
  auto bytes = gateway::ReadBoundedFile(path, 3U);
  ASSERT_TRUE(bytes.ok());
  ASSERT_EQ(bytes->size(), 3U);
  EXPECT_EQ((*bytes)[0], static_cast<std::byte>('a'));
  EXPECT_EQ((*bytes)[1], static_cast<std::byte>('b'));
  EXPECT_EQ((*bytes)[2], static_cast<std::byte>('c'));
}

TEST(GatewayFileStorageTest, RejectsMissingAndOversizedFiles) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  EXPECT_EQ(gateway::ReadBoundedFile(temp.path() / "missing.bin", 4U).status(),
            pw::Status::NotFound());
  const auto path = temp.path() / "oversized.bin";
  ASSERT_TRUE(WriteTextFile(path, "12345"));
  EXPECT_EQ(gateway::ReadBoundedFile(path, 4U).status(),
            pw::Status::ResourceExhausted());
  const auto dir_path = temp.path() / "subdir";
  std::filesystem::create_directories(dir_path);
  EXPECT_EQ(gateway::ReadBoundedFile(dir_path, 4U).status(),
            pw::Status::NotFound());
  const auto link_path = temp.path() / "symlink.bin";
  std::filesystem::create_symlink(path, link_path);
  EXPECT_FALSE(gateway::ReadBoundedFile(link_path, 16U).ok());
}

TEST(GatewayFileStorageTest, AtomicWriteReplacesTargetAndCanBeReadBack) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const std::array<std::byte, 4> first = {
      static_cast<std::byte>('t'), static_cast<std::byte>('e'),
      static_cast<std::byte>('s'), static_cast<std::byte>('t')};
  const auto target = temp.path() / "payload.bin";
  ASSERT_TRUE(gateway::WriteAtomicFile(temp.path(), "payload.bin", first).ok());
  ASSERT_TRUE(std::filesystem::exists(target));
  EXPECT_FALSE(std::filesystem::exists(temp.path() / ".payload.bin.tmp"));
  auto initial = gateway::ReadBoundedFile(target, 4U);
  ASSERT_TRUE(initial.ok());
  ASSERT_EQ(initial->size(), 4U);
  EXPECT_EQ((*initial)[0], first[0]);

  const std::array<std::byte, 2> second = {
      static_cast<std::byte>('o'), static_cast<std::byte>('k')};
  ASSERT_TRUE(
      gateway::WriteAtomicFile(temp.path(), "payload.bin", second).ok());
  auto replaced = gateway::ReadBoundedFile(target, 2U);
  ASSERT_TRUE(replaced.ok());
  ASSERT_EQ(replaced->size(), 2U);
  EXPECT_EQ((*replaced)[0], second[0]);
  EXPECT_EQ((*replaced)[1], second[1]);
}

TEST(BoundedFileTransferHandlerTest, RejectsPathTraversal) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  gateway::BoundedFileTransferHandler handler(
      7U, temp.path(), "../outside.bin", 16U);
  EXPECT_FALSE(handler.PrepareRead().ok());
  EXPECT_FALSE(handler.PrepareWrite().ok());
}

TEST(BoundedFileTransferHandlerTest, RejectsFilesLargerThanResourceLimit) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  ASSERT_TRUE(WriteTextFile(temp.path() / "payload.bin", "12345"));
  gateway::BoundedFileTransferHandler handler(7U, temp.path(), "payload.bin",
                                               4U);
  EXPECT_FALSE(handler.PrepareRead().ok());
}

TEST(BoundedFileTransferHandlerTest, CancelledWritePreservesPublishedFile) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  const auto target = temp.path() / "payload.bin";
  ASSERT_TRUE(WriteTextFile(target, "previous-complete-image"));

  gateway::BoundedFileTransferHandler handler(
      7U, temp.path(), "payload.bin", 64U);
  ASSERT_TRUE(handler.PrepareWrite().ok());

  EXPECT_EQ(handler.FinalizeWrite(pw::Status::Cancelled()),
            pw::Status::Cancelled());

  auto preserved = gateway::ReadBoundedFile(target, 64U);
  ASSERT_TRUE(preserved.ok());
  const std::string contents(
      reinterpret_cast<const char*>(preserved->data()), preserved->size());
  EXPECT_EQ(contents, "previous-complete-image");
  EXPECT_FALSE(std::filesystem::exists(temp.path() / ".payload.bin.tmp"));
}

TEST(BoundedFileTransferHandlerTest, PreparesAndClosesValidRead) {
  TemporaryDirectory temp;
  ASSERT_FALSE(temp.path().empty());
  ASSERT_TRUE(WriteTextFile(temp.path() / "payload.bin", "data"));
  gateway::BoundedFileTransferHandler handler(7U, temp.path(), "payload.bin",
                                               4U);
  ASSERT_TRUE(handler.PrepareRead().ok());
  EXPECT_EQ(handler.ResourceSize(), 4U);
  handler.FinalizeRead(pw::OkStatus());
}

}  // namespace
