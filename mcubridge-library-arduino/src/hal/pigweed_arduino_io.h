#pragma once

#include <Arduino.h>
#undef min
#undef max
#ifndef NUM_ANALOG_INPUTS
#define NUM_ANALOG_INPUTS 0
#endif
#include <stdint.h>

#include <pw_analog/analog_input.h>
#include <pw_chrono/system_clock.h>
#include <pw_digital_io/digital_io.h>
#include <pw_result/result.h>
#include <pw_status/status.h>

namespace pw::digital_io {

class ArduinoDigitalIn final : public DigitalIn {
 public:
  explicit constexpr ArduinoDigitalIn(uint8_t pin, bool pullup = false,
                                       bool configure_pin = true)
      : pin_(pin), pullup_(pullup), configure_pin_(configure_pin) {}

 private:
  Status DoEnable(bool enable) override;
  Result<State> DoGetState() override;
  uint8_t pin_;
  bool pullup_;
  bool configure_pin_;
  bool enabled_ = false;
};

class ArduinoDigitalOut final : public DigitalOut {
 public:
  explicit constexpr ArduinoDigitalOut(uint8_t pin,
                                       State initial_state = State::kInactive)
      : pin_(pin), initial_state_(initial_state) {}

 private:
  Status DoEnable(bool enable) override;
  Status DoSetState(State state) override;
  uint8_t pin_;
  State initial_state_;
  bool enabled_ = false;
};

class ArduinoDigitalInOut final : public DigitalInOut {
 public:
  explicit constexpr ArduinoDigitalInOut(
      uint8_t pin, bool pullup = false,
      State initial_state = State::kInactive, bool configure_pin = true)
      : pin_(pin),
        pullup_(pullup),
        initial_state_(initial_state),
        configure_pin_(configure_pin) {}

 private:
  Status DoEnable(bool enable) override;
  Result<State> DoGetState() override;
  Status DoSetState(State state) override;
  uint8_t pin_;
  bool pullup_;
  State initial_state_;
  bool configure_pin_;
  bool enabled_ = false;
};

}  // namespace pw::digital_io

namespace pw::analog {

class ArduinoAnalogInput final : public AnalogInput {
 public:
  explicit constexpr ArduinoAnalogInput(uint8_t pin, int32_t max_sample = 1023)
      : pin_(pin), max_sample_(max_sample) {}

  Limits GetLimits() const override { return Limits{.min = 0, .max = max_sample_}; }
  Result<int32_t> TryReadUntil(
      pw::chrono::SystemClock::time_point /*deadline*/) override {
    return static_cast<int32_t>(::analogRead(pin_));
  }

 private:
  uint8_t pin_;
  int32_t max_sample_;
};

}  // namespace pw::analog
