#include <Arduino.h>

#include <pw_bytes/span.h>
#include <pw_status/status.h>
#include <pw_status/status_with_size.h>
#include <pw_sys_io/sys_io.h>

extern "C" void pw_sys_io_samd_Init() { Serial1.begin(115200); }

namespace pw::sys_io {

Status ReadByte(std::byte* dest) {
  while (true) {
    const Status status = TryReadByte(dest);
    if (status.ok()) return status;
  }
}

Status TryReadByte(std::byte* dest) {
  if (!Serial1.available()) return Status::Unavailable();
  *dest = static_cast<std::byte>(Serial1.read());
  return OkStatus();
}

Status WriteByte(std::byte value) {
  Serial1.write(static_cast<uint8_t>(value));
  return OkStatus();
}

StatusWithSize WriteLine(std::string_view value) {
  StatusWithSize result = WriteBytes(as_bytes(span(value)));
  if (!result.ok()) return result;
  const StatusWithSize newline = WriteBytes(as_bytes(span("\r\n", 2)));
  return StatusWithSize(newline.status(), result.size() + newline.size());
}

}  // namespace pw::sys_io
