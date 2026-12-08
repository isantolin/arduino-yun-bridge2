#define BRIDGE_ENABLE_TEST_INTERFACE 1

#include <array>

#include "Bridge.h"
#include "BridgeTestInterface.h"
#include "fsm/bridge_fsm.h"
#include "pw_unit_test/framework.h"
#include "test_support.h"

// Global stubs for host environment
Stream* g_arduino_stream_delegate = nullptr;
HardwareSerial Serial;
HardwareSerial Serial1;
namespace {
using bridge::test::TestAccessor;

TEST(FsmMutualAuth, FsmInitialState) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  EXPECT_TRUE(ba.isUnsynchronized());
}

TEST(FsmMutualAuth, IgnoresEventsUntilStartedAndUnhandledEvents) {
  bridge::fsm::BridgeFsm fsm;

  // Events received before start are ignored.
  EXPECT_FALSE(fsm.is_started());
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());

  fsm.start();
  EXPECT_TRUE(fsm.is_started());

  // STARTUP ignores events that are not reset/failure/timeout.
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::STARTUP, fsm.state());
  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());

  // FAULT ignores everything except reset.
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());
  fsm.receive(bridge::fsm::Event::kReset);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());

  // UNSYNCHRONIZED ignores events that cannot begin a handshake.
  fsm.receive(bridge::fsm::Event::kBaudrateApplied);
  EXPECT_EQ(bridge::fsm::StateId::UNSYNCHRONIZED, fsm.state());
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::HANDSHAKE, fsm.state());

  // HANDSHAKE ignores events other than completion, reset, failure or timeout.
  fsm.receive(bridge::fsm::Event::kBaudrateApplied);
  EXPECT_EQ(bridge::fsm::StateId::HANDSHAKE, fsm.state());
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  EXPECT_EQ(bridge::fsm::StateId::SYNCHRONIZED, fsm.state());

  // SYNCHRONIZED ignores duplicate completion events.
  fsm.receive(bridge::fsm::Event::kHandshakeComplete);
  EXPECT_EQ(bridge::fsm::StateId::SYNCHRONIZED, fsm.state());
  fsm.receive(bridge::fsm::Event::kBaudrateChange);
  EXPECT_EQ(bridge::fsm::StateId::CHANGING_BAUDRATE, fsm.state());

  // CHANGING_BAUDRATE ignores events outside its completion/reset/failure/
  // timeout set and returns to synchronized only on baudrate application.
  fsm.receive(bridge::fsm::Event::kEnterBootloader);
  EXPECT_EQ(bridge::fsm::StateId::CHANGING_BAUDRATE, fsm.state());
  fsm.receive(bridge::fsm::Event::kBaudrateApplied);
  EXPECT_EQ(bridge::fsm::StateId::SYNCHRONIZED, fsm.state());

  fsm.receive(bridge::fsm::Event::kEnterBootloader);
  EXPECT_EQ(bridge::fsm::StateId::ENTERING_BOOTLOADER, fsm.state());
  fsm.receive(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(bridge::fsm::StateId::ENTERING_BOOTLOADER, fsm.state());
  fsm.receive(bridge::fsm::Event::kTimeout);
  EXPECT_EQ(bridge::fsm::StateId::FAULT, fsm.state());
}

TEST(FsmMutualAuth, MutualAuthSuccess) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  EXPECT_TRUE(ba.isSynchronized());
}

TEST(FsmMutualAuth, MutualAuthFailureToStartup) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.trigger(bridge::fsm::Event::kHandshakeStart);
  ba.trigger(bridge::fsm::Event::kHandshakeFailed);
  // Observed behavior: Handshake failure resets to Startup
  EXPECT_TRUE(ba.getStartupStabilizing());
}

TEST(FsmMutualAuth, FsmTimeoutToFault) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  ba.trigger(bridge::fsm::Event::kTimeout);
  // Observed behavior: Timeout from synchronized goes to Fault
  EXPECT_TRUE(ba.isFault());
}

TEST(FsmMutualAuth, FsmHandshakeTimeoutToFault) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.trigger(bridge::fsm::Event::kHandshakeStart);
  EXPECT_EQ(static_cast<int>(bridge::fsm::StateId::HANDSHAKE),
            static_cast<int>(ba.get_state_id()));
  ba.trigger(bridge::fsm::Event::kTimeout);
  // Fail-safe requirement: EvTimeout during handshake must transition to FAULT
  EXPECT_TRUE(ba.isFault());
}

TEST(FsmMutualAuth, FsmBaudrateChangeRoundTrip) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  ba.trigger(bridge::fsm::Event::kBaudrateChange);
  EXPECT_EQ(static_cast<int>(bridge::fsm::StateId::CHANGING_BAUDRATE),
            static_cast<int>(ba.get_state_id()));
  // The link remains logically synchronized while the baudrate is changing.
  EXPECT_TRUE(ba.isSynchronized());

  ba.trigger(bridge::fsm::Event::kBaudrateApplied);
  EXPECT_EQ(static_cast<int>(bridge::fsm::StateId::SYNCHRONIZED),
            static_cast<int>(ba.get_state_id()));
  EXPECT_TRUE(ba.isSynchronized());
}

TEST(FsmMutualAuth, FsmBootloaderEntryAndReset) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  ba.trigger(bridge::fsm::Event::kEnterBootloader);
  EXPECT_EQ(static_cast<int>(bridge::fsm::StateId::ENTERING_BOOTLOADER),
            static_cast<int>(ba.get_state_id()));
  EXPECT_TRUE(!ba.isSynchronized());

  ba.trigger(bridge::fsm::Event::kReset);
  EXPECT_TRUE(ba.isUnsynchronized());
}

TEST(FsmMutualAuth, FsmResetRecoversFault) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();
  ba.trigger(bridge::fsm::Event::kTimeout);
  EXPECT_TRUE(ba.isFault());

  ba.trigger(bridge::fsm::Event::kReset);
  EXPECT_TRUE(ba.isUnsynchronized());
  EXPECT_TRUE(!ba.isFault());
}

TEST(FsmMutualAuth, FsmTimeoutFromStartupAndUnsynchronized) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);

  // A failed handshake returns to STARTUP; timeout there must fail safe.
  ba.trigger(bridge::fsm::Event::kHandshakeStart);
  ba.trigger(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_TRUE(ba.getStartupStabilizing());
  ba.trigger(bridge::fsm::Event::kTimeout);
  EXPECT_TRUE(ba.isFault());

  // Reset returns to UNSYNCHRONIZED, where timeout also fails safe.
  ba.trigger(bridge::fsm::Event::kReset);
  EXPECT_TRUE(ba.isUnsynchronized());
  ba.trigger(bridge::fsm::Event::kTimeout);
  EXPECT_TRUE(ba.isFault());
}

TEST(FsmMutualAuth, FsmTimeoutFromBaudrateChangeAndBootloader) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  ba.trigger(bridge::fsm::Event::kBaudrateChange);
  EXPECT_EQ(static_cast<int>(bridge::fsm::StateId::CHANGING_BAUDRATE),
            static_cast<int>(ba.get_state_id()));
  ba.trigger(bridge::fsm::Event::kTimeout);
  EXPECT_TRUE(ba.isFault());

  ba.trigger(bridge::fsm::Event::kReset);
  ba.setSynchronized();
  ba.trigger(bridge::fsm::Event::kEnterBootloader);
  EXPECT_EQ(static_cast<int>(bridge::fsm::StateId::ENTERING_BOOTLOADER),
            static_cast<int>(ba.get_state_id()));
  ba.trigger(bridge::fsm::Event::kTimeout);
  EXPECT_TRUE(ba.isFault());
}

TEST(FsmMutualAuth, FsmHandshakeFailedFromSynchronizedStates) {
  BiStream stream;
  reset_bridge_core(Bridge, stream);
  auto& ba = TestAccessor::create(Bridge);
  ba.setSynchronized();

  ba.trigger(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_TRUE(ba.getStartupStabilizing());

  ba.trigger(bridge::fsm::Event::kReset);
  ba.setSynchronized();
  ba.trigger(bridge::fsm::Event::kBaudrateChange);
  ba.trigger(bridge::fsm::Event::kHandshakeFailed);
  EXPECT_TRUE(ba.getStartupStabilizing());
}

}  // namespace
