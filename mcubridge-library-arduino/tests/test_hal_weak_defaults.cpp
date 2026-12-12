#include <BridgeFaultInjection.h>

#include <array>
#include <cstdint>

#include "hal/hal_internal.h"
#include "protocol/mcu_wire.pb.h"
#include "protocol/rpc_protocol.h"
#include "pw_unit_test/framework.h"

bool g_host_has_sd = false;
bool g_host_fs_enabled = false;

// Test weak defaults in hal.cpp when not overridden by a mock.
TEST(HalWeakDefaults, WithoutMock) {
  const bool original_sd = g_host_has_sd;
  const bool original_fs = g_host_fs_enabled;

  g_host_has_sd = false;
  g_host_fs_enabled = false;

  EXPECT_FALSE(bridge::hal::hasSD());

  const auto remove_res = bridge::hal::removeFile("test.txt");
  EXPECT_TRUE(remove_res.IsUnimplemented());

  rpc_pb_Capabilities caps = rpc_pb_Capabilities_init_default;
  bridge::hal::fillCapabilities(caps);
  EXPECT_FALSE(caps.sd);
  EXPECT_EQ(caps.dig, NUM_DIGITAL_PINS);
  EXPECT_EQ(caps.ana, NUM_ANALOG_INPUTS);

  const auto wm = bridge::hal::getStackWatermark();
  EXPECT_EQ(wm.used_bytes, 0U);
  EXPECT_EQ(wm.budget_bytes, 0U);

  g_host_has_sd = original_sd;
  g_host_fs_enabled = original_fs;

  EXPECT_TRUE(bridge::hal::isReservedSerialPin(0U));
  EXPECT_TRUE(bridge::hal::isReservedSerialPin(1U));
  EXPECT_FALSE(bridge::hal::isReservedSerialPin(2U));
}

TEST(HalSramProbe, DetectsPrimaryAndComplementCorruption) {
  using bridge::test::fault::FaultPoint;
  bridge::test::fault::reset();
  bridge::test::fault::enable(FaultPoint::BRIDGE_SRAM_PROBE_FAIL);
  EXPECT_FALSE(bridge::hal::platform::runSramScratchProbe());

  bridge::test::fault::reset();
  bridge::test::fault::enable(FaultPoint::BRIDGE_SRAM_COMPLEMENT_FAIL);
  EXPECT_FALSE(bridge::hal::platform::runSramScratchProbe());

  bridge::test::fault::reset();
  EXPECT_TRUE(bridge::hal::platform::runSramScratchProbe());
  bridge::test::fault::reset();
}

TEST(HalCounterNonce, ValidatesBoundsAndIncrements) {
  const std::array<uint8_t, 4> secret = {'t', 'e', 's', 't'};
  std::array<uint8_t, rpc::RPC_HANDSHAKE_NONCE_LENGTH> nonce{};
  std::array<uint8_t, 4> short_out{0xAAU, 0xBBU, 0xCCU, 0xDDU};

  uint64_t counter = 0U;
  EXPECT_FALSE(bridge::hal::internal::fillCounterNonce(secret, 1U, counter,
                                                       short_out));
  EXPECT_EQ(counter, 0U);

  uint64_t maxed = UINT64_MAX;
  EXPECT_FALSE(
      bridge::hal::internal::fillCounterNonce(secret, 1U, maxed, nonce));
  EXPECT_EQ(maxed, UINT64_MAX);

  EXPECT_FALSE(bridge::hal::internal::fillCounterNonce(
      pw::span<const uint8_t>(), 1U, counter, nonce));
  EXPECT_EQ(counter, 0U);

  EXPECT_TRUE(
      bridge::hal::internal::fillCounterNonce(secret, 1U, counter, nonce));
  EXPECT_EQ(counter, 1U);
}
