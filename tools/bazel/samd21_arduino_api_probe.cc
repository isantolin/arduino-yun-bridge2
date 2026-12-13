#include <ArduinoAPI.h>

static_assert(ARDUINO_API_VERSION == 10502, "Unexpected ArduinoCore-API revision");

namespace {

class Samd21ApiPrintProbe final : public arduino::Print {
 public:
  using arduino::Print::write;

  size_t write(uint8_t) override { return 1; }
};

}  // namespace

void Samd21ArduinoApiProbe() {
  Samd21ApiPrintProbe sink;
  (void)sink.print("SAMD21 Arduino API");
}
