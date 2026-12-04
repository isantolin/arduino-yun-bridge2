#pragma once

// Compile-only FlashStorage surface for the SAMD21 Bazel library check.
// The firmware target must resolve the real Arduino FlashStorage library.
template <typename T>
class BridgeFlashStorageStub {
 public:
  T read() const { return value_; }
  void write(T value) { value_ = value; }

 private:
  T value_{};
};

#define FlashStorage(name, type) static BridgeFlashStorageStub<type> name
